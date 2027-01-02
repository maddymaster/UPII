"""Local inference provider for UPII.

Wraps Ollama (the default) and an optional remote Gemini endpoint behind a
deterministic, mock-fallback interface.  The :class:`LocalLLM` class is the
public entry point; its :meth:`~LocalLLM.answer` method returns a structured
:class:`Answer` with a reliable abstention flag and citation indices.

Constants ``NOT_FOUND_TOKEN``, ``NOT_FOUND_VARIANT_RE`` and ``REASK_UNCITED``
control when an answer counts as "not found" and whether an uncited answer is
asked once more — configurable by environment before import.
"""
import ollama
import json
import os
import re
import time
from dataclasses import dataclass, field
import urllib.request
import urllib.error
from urllib.parse import urlsplit
from ipaddress import ip_address
from typing import Dict, List, Optional, Tuple
from upii.core.config import config
from upii.core.types import Chunk
from upii.core.errors import ModelError, ModelUnavailableError
from upii.analysis.verification import (
    VerificationResult,
    sanitize_citations,
    verify_answer,
)

PROVIDERS = ("local", "remote")

# Whether an unspecified OLLAMA_HOST (0.0.0.0, ::) is reported as "local". A client
# connects to such an address on this machine. Set to False to report it as remote.
_UNSPECIFIED_HOST_IS_LOCAL = True

# The model's abstention signal, and the message shown in its place.
NOT_FOUND_TOKEN = "NOT_FOUND"
NOT_FOUND_MESSAGE = "Not found in your memory."
# Citations as the choice between a first and a second answer has always read them: one plain
# number of up to three digits. Lists and padded numbers are cited and shown, but do not
# change which answer that is.
_PLAIN_CITATION_RE = re.compile(r"\[(\d{1,3})\]")
_NOT_FOUND_RE = re.compile(r"\bNOT_FOUND\b")
_NOT_FOUND_VARIANT_RE = re.compile(r"\bNOT[ -]?FOUND\b")  # NOT FOUND, NOT-FOUND, NOTFOUND

# Re-ask once when a found answer cites no source (T-062). Module constant for now;
# moving it to config is a follow-up (config.py is outside this change).
REASK_UNCITED = True

# Replies that are a provider failure, not a model answer: never re-asked.
_PROVIDER_ERROR_PREFIXES = (
    "Gemini API Error:",
    "Connection Failed:",
    "Error: Empty or malformed response from Gemini.",
)


def estimate_tokens(text: Optional[str]) -> int:
    """Rough token count when the model reports none: about 4 characters per token, at least 1."""
    return max(1, len(text or "") // 4)


@dataclass
class Usage:
    """Tokens and latency of one model call. Holds counts only, never prompt or answer text.

    ``input_tokens`` / ``output_tokens`` come from the model response (Ollama
    ``prompt_eval_count`` / ``eval_count``; Gemini ``usageMetadata.promptTokenCount`` /
    ``candidatesTokenCount``). When the response carries no count (an error reply), :func:`estimate_tokens` fills it in and ``estimated`` is True.
    ``latency_ms`` is wall-clock time around the call, retries included.
    """
    input_tokens: int
    output_tokens: int
    latency_ms: int
    model: str
    estimated: bool

    def to_dict(self) -> Dict:
        """Serialize usage counts and metadata as a plain dict for JSON output."""
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "latency_ms": self.latency_ms, "model": self.model, "estimated": self.estimated}


@dataclass
class Answer:
    """Result of :meth:`LocalLLM.answer`."""
    text: str
    found: bool
    cited: List[int] = field(default_factory=list)  # 1-based indices into the chunks given
    usage: Optional[Usage] = None  # None when no model was called; with a re-ask, both calls summed
    reask: Optional[Usage] = None  # the re-ask call alone; None when there was no re-ask (internal)
    verification: Optional[VerificationResult] = None  # deterministic citation & groundedness check


def _sum_usage(first: Usage, second: Usage) -> Usage:
    """What an answer cost over two model calls: counts and latency added."""
    return Usage(input_tokens=first.input_tokens + second.input_tokens,
                 output_tokens=first.output_tokens + second.output_tokens,
                 latency_ms=first.latency_ms + second.latency_ms,
                 model=second.model, estimated=first.estimated or second.estimated)


class LocalLLM:
    """Interface to Inference: Ollama on this machine, or Gemini when explicitly chosen."""

    def __init__(self, provider: Optional[str] = None):
        """``provider`` overrides ``config.llm_provider`` ("local" | "remote").

        Remote (Gemini) is used only when the provider is "remote"; a GEMINI_API_KEY
        alone never routes answers off the machine. Asking for remote without a key
        raises :class:`ModelError` rather than quietly answering locally.
        """
        self.provider = str(provider or getattr(config, "llm_provider", "local") or "local").strip().lower()
        if self.provider not in PROVIDERS:
            raise ModelError(f"llm_provider must be 'local' or 'remote', got {self.provider!r}")
        self.model = config.llm_model
        self.gemini_key = getattr(config, 'gemini_api_key', None)
        self.gemini_model = getattr(config, 'gemini_model', 'gemini-1.5-flash')
        self.is_mock = False
        self._gemini_usage: Optional[Dict] = None  # usageMetadata of the last Gemini reply
        self._ollama_host: Optional[str] = None

        self.use_gemini = self.provider == "remote"
        if self.use_gemini and not (self.gemini_key and self.gemini_key not in ("", "YOUR_API_KEY")):
            raise ModelError("llm_provider is 'remote' but GEMINI_API_KEY is not set")

        if not self.use_gemini:
            self._check_ollama_connection()

    @staticmethod
    def _resolve_ollama_host() -> str:
        """The effective OLLAMA_HOST that the client library will connect to.

        Returns the raw host value (no protocol), which may be empty when
        ``OLLAMA_HOST`` is unset — in which case the ollama client defaults
        to ``http://localhost:11434``.
        """
        return (os.environ.get("OLLAMA_HOST") or "").strip()

    @staticmethod
    def _ollama_hostname(host: str) -> str:
        """The machine name in an OLLAMA_HOST value, without scheme or port.

        Parsed with ``urllib.parse.urlsplit``, as the overlay does. A bare IPv6
        address such as ``::1`` is bracketed first so it parses as a host.
        """
        h = (host or "").strip()
        if not h:
            return ""
        if "://" not in h:
            # Bare IPv6 (two or more colons, not already bracketed).
            if h.count(":") >= 2 and not h.startswith("["):
                h = f"[{h}]"
            h = "http://" + h
        try:
            return urlsplit(h).hostname or ""
        except ValueError:
            return h.lower()

    @staticmethod
    def _is_loopback(host: str) -> bool:
        """True when *host* points at this machine: unset, localhost, a loopback
        address (127.0.0.0/8, ::1), or an unspecified address when
        ``_UNSPECIFIED_HOST_IS_LOCAL`` is True. Accepts a scheme and a port."""
        name = LocalLLM._ollama_hostname(host)
        if not name or name == "localhost":
            return True
        try:
            ip = ip_address(name)
        except ValueError:
            return False
        if ip.is_loopback:
            return True
        return ip.is_unspecified and _UNSPECIFIED_HOST_IS_LOCAL

    def _effective_ollama_host(self) -> str:
        """Raw host string for Ollama, empty when unset.

        When ``OLLAMA_HOST`` is unset the library defaults to localhost;
        we return "localhost" so callers can detect that case uniformly.
        """
        if self._ollama_host is None:
            raw = self._resolve_ollama_host()
            self._ollama_host = ("localhost" if not raw else raw).strip()
        return self._ollama_host

    def _ollama_location(self) -> str:
        """'local' for loopback Ollama, 'remote(<host>)' otherwise."""
        host = self._effective_ollama_host()
        # Normalize the display host (add protocol if needed).
        display = host
        if display and "://" not in display:
            display = f"http://{display}"
        return "local" if self._is_loopback(host) else f"remote({display})"

    def model_info(self) -> Dict[str, str]:
        """The model that answers. Provider "mock" means that none does: Ollama is unreachable
        or the last call failed, and :meth:`generate` raises instead of replying.

        Returns location "local" for any Ollama on a loopback address (localhost,
        127.0.0.x, ::1) or when the host is unset (defaults to localhost). Returns
        location "remote(<host>)" when OLLAMA_HOST points at another machine.
        """
        if self.use_gemini:
            return {"name": self.gemini_model, "provider": "gemini", "location": "remote"}
        if self.is_mock:
            return {"name": "mock", "provider": "mock", "location": "local"}
        return {"name": self.model, "provider": "ollama", "location": self._ollama_location()}

    def model_label(self) -> str:
        """``"llama3.2 (ollama, local)"`` — for CLI output."""
        m = self.model_info()
        return f"{m['name']} ({m['provider']}, {m['location']})"

    def _check_ollama_connection(self):
        try:
            ollama.list()
        except:
            self.is_mock = True

    def _call_gemini(self, prompt: str) -> str:
        """Calls Google Gemini API via REST (Standard Lib)."""
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.gemini_model}:generateContent?key={self.gemini_key}"
        headers = {"Content-Type": "application/json"}
        data = {
            "contents": [{
                "parts": [{"text": prompt}]
            }]
        }
        
        try:
            req = urllib.request.Request(url, data=json.dumps(data).encode('utf-8'), headers=headers, method='POST')
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode('utf-8'))
                self._gemini_usage = result.get('usageMetadata') if isinstance(result, dict) else None
                # Extract text from Candidate -> Content -> Parts
                try:
                    return result['candidates'][0]['content']['parts'][0]['text']
                except (KeyError, IndexError):
                    return "Error: Empty or malformed response from Gemini."
        except urllib.error.HTTPError as e:
            # Surface the actual API message (e.g. "API key expired") instead of just the status.
            detail = e.reason
            try:
                body = json.loads(e.read().decode('utf-8'))
                detail = body.get('error', {}).get('message', detail)
            except Exception:
                pass
            return f"Gemini API Error: {e.code} {detail}"
        except Exception as e:
            return f"Connection Failed: {e}"

    def generate(self, prompt: str) -> str:
        """Model-generated text for *prompt*; raises when no model is available."""
        return self._generate_with_usage(prompt)[0]

    def _generate_with_usage(self, prompt: str) -> Tuple[str, Usage]:
        """Model text plus the :class:`Usage` of the call that produced it."""
        start = time.perf_counter()
        text, counts = self._generate_raw(prompt)
        latency_ms = int(round((time.perf_counter() - start) * 1000))
        n_in, n_out = counts
        estimated = n_in is None or n_out is None
        if n_in is None:
            n_in = estimate_tokens(prompt)
        if n_out is None:
            n_out = estimate_tokens(text)
        return text, Usage(input_tokens=int(n_in), output_tokens=int(n_out), latency_ms=latency_ms,
                           model=self.model_info()["name"], estimated=estimated)

    @staticmethod
    def _count(value) -> Optional[int]:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

    def _generate_raw(self, prompt: str) -> Tuple[str, Tuple[Optional[int], Optional[int]]]:
        """Model text and the (input, output) token counts the response reports, or None each."""
        if self.use_gemini:
            self._gemini_usage = None
            text = self._call_gemini(prompt)
            meta = self._gemini_usage if isinstance(self._gemini_usage, dict) else {}
            return text, (self._count(meta.get("promptTokenCount")),
                          self._count(meta.get("candidatesTokenCount")))

        if self.is_mock:
            # Look again: the user may have started Ollama since the last failure.
            self.is_mock = False
            self._check_ollama_connection()
            if self.is_mock:
                raise ModelUnavailableError(
                    "Ollama is not reachable, so there is no model to answer. "
                    "Start Ollama (`ollama serve`) and try again.")

        try:
            response = ollama.generate(model=self.model, prompt=prompt)
        except Exception as e_gpu:
            try:
                print(f"[WARN] GPU Generation failed ({e_gpu}). Retrying with CPU only...")
                response = ollama.generate(model=self.model, prompt=prompt, options={'num_gpu': 0})
            except Exception as e_cpu:
                self.is_mock = True
                raise ModelUnavailableError(
                    f"The model '{self.model}' did not answer. Check that it is installed "
                    f"(`ollama list`), or install it with `ollama pull {self.model}`.") from e_cpu
        return response['response'], (self._count(response.get('prompt_eval_count')),
                                       self._count(response.get('eval_count')))

    def _answer_prompt(self, question: str, chunks: List[Chunk]) -> str:
        context_str = ""
        if chunks:
            for i, chunk in enumerate(chunks):
                context_str += f"Source [{i+1}] (ID: {chunk.doc_hash}):\n{chunk.text}\n---\n"
        else:
            context_str = "No specific local files found."

        # Adaptive Prompt based on engine
        system_instruction = "You are my second brain. You are me, but with perfect memory."
        if self.use_gemini:
            system_instruction += " Speak in my voice: direct, professional, and concise. Do not sound like a generic AI assistant."

        return f"""{system_instruction}

Context from my digital life:
{context_str}

User/My Query: {question}

Instructions:
1. Answer using the context provided as your primary memory.
2. If drafting content, adopt the style found in the context.
3. If the context does not contain the answer, your whole reply must be exactly {NOT_FOUND_TOKEN}: no explanation, no apology, no sentence saying you could not find it. Do not guess.
4. NEVER say "As an AI" or "I am a large language model" or mention "Gemini". You are my Second Brain.
5. CITE YOUR SOURCES like [1] only if you are referencing specific facts from my files.
6. Be concise, direct, and helpful.

Answer:"""

    def _reask_prompt(self, question: str, chunks: List[Chunk]) -> str:
        """The answer prompt plus a stricter instruction to cite (used once, by :meth:`answer`)."""
        base = self._answer_prompt(question, chunks).rstrip()[: -len("Answer:")].rstrip()
        return base + f"""
7. Your previous answer cited no source. Answer again. Put the source number, like [1], after every fact you use.
8. Use only the source numbers listed above. If the context does not contain the answer, reply with exactly {NOT_FOUND_TOKEN} and nothing else.

Answer:"""

    def _is_provider_error(self, text: str) -> bool:
        """True for provider failures (not a model answer worth re-asking)."""
        return self.is_mock or text.startswith(_PROVIDER_ERROR_PREFIXES)

    def answer(self, question: str, chunks: List[Chunk]) -> "Answer":
        """Grounded answer with a structured abstention flag and the sources it cites.

        No context -> not found, and the model is never called. Otherwise the model
        is told to reply with ``NOT_FOUND`` when the context lacks the answer; that
        token (not any particular wording) sets ``found=False``. ``cited`` holds the
        1-based source numbers the answer actually references, so callers list only
        those — never citations for an answer that has none.

        Uppercase variants ("NOT FOUND", "NOT-FOUND") are also treated as abstentions
        when the answer cites no source. A cited variant (e.g. "404 NOT FOUND [1]")
        survives because the citation proves it is quoting a document, not declining.

        A found answer that cites nothing is asked once more with a stricter instruction
        to cite (``REASK_UNCITED``). The second answer is kept only if it cites at least
        one source as a plain [n] and every such [n] is a source that was in the context; otherwise
        the first answer is returned unchanged (found, ``cited=[]``), and callers show
        the closest passage as before. Never more than one re-ask; provider errors are not
        re-asked. ``usage`` then covers both calls.

        Raises :class:`ModelUnavailableError` when the model does not reply, at the first call
        or at the re-ask. There is no stand-in answer.

        If the re-ask replies with the ``NOT_FOUND`` token (or an uncited uppercase
        variant, the same rule as the first call), the answer is not found (T-063): a
        model that declined in its own words and then confirms with the token is
        reported as an abstention, not as an uncited answer.
        """
        if not chunks:
            return Answer(
                text=NOT_FOUND_MESSAGE,
                found=False,
                cited=[],
                verification=verify_answer(NOT_FOUND_MESSAGE, [], found=False, cited=[]),
            )
        text, usage = self._generate_with_usage(self._answer_prompt(question, chunks))
        raw = (text or "").strip()
        # The model was called, so even an abstention carries its usage.
        if _NOT_FOUND_RE.search(raw):
            return Answer(
                text=NOT_FOUND_MESSAGE,
                found=False,
                cited=[],
                usage=usage,
                verification=verify_answer(NOT_FOUND_MESSAGE, chunks, found=False, cited=[]),
            )
        cleaned, cited, stripped = sanitize_citations(raw, len(chunks))
        # Uppercase NOT FOUND / NOT-FOUND without citations -> abstain.
        if not cited and _NOT_FOUND_VARIANT_RE.search(raw):
            return Answer(
                text=NOT_FOUND_MESSAGE,
                found=False,
                cited=[],
                usage=usage,
                verification=verify_answer(NOT_FOUND_MESSAGE, chunks, found=False, cited=[]),
            )
        if cited or not REASK_UNCITED or self._is_provider_error(raw):
            v = verify_answer(cleaned, chunks, found=True, cited=cited, stripped_citations=stripped)
            return Answer(text=cleaned, found=True, cited=cited, usage=usage, verification=v)

        # A model lost here raises, as on the first call: an answer cut short is no answer.
        text2, usage2 = self._generate_with_usage(self._reask_prompt(question, chunks))
        total = _sum_usage(usage, usage2)
        raw2 = (text2 or "").strip()
        numbers = [int(n) for n in _PLAIN_CITATION_RE.findall(raw2)]
        # The re-ask abstains with the token: not found (T-063). Same rule as the first call.
        if not self._is_provider_error(raw2) and (
                _NOT_FOUND_RE.search(raw2)
                or (not any(1 <= n <= len(chunks) for n in numbers) and _NOT_FOUND_VARIANT_RE.search(raw2))):
            return Answer(
                text=NOT_FOUND_MESSAGE,
                found=False,
                cited=[],
                usage=total,
                reask=usage2,
                verification=verify_answer(NOT_FOUND_MESSAGE, chunks, found=False, cited=[]),
            )
        keep = (numbers and all(1 <= n <= len(chunks) for n in numbers)
                and not self._is_provider_error(raw2))
        if keep:
            cleaned2, cited2, stripped2 = sanitize_citations(raw2, len(chunks))
            v2 = verify_answer(cleaned2, chunks, found=True, cited=cited2, stripped_citations=stripped2)
            return Answer(text=cleaned2, found=True, cited=cited2, usage=total, reask=usage2, verification=v2)
        v1 = verify_answer(cleaned, chunks, found=True, cited=[], stripped_citations=stripped)
        return Answer(text=cleaned, found=True, cited=[], usage=total, reask=usage2, verification=v1)

    def answer_with_citations(self, question: str, chunks: List[Chunk]) -> str:
        """Generates an answer using the provided chunks as context (raw model text)."""
        return self.generate(self._answer_prompt(question, chunks))
