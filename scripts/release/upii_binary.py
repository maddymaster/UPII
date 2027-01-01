"""Entry point of the standalone ``upii`` binary (see ``upii.spec``).

Python starts helper processes for multiprocessing by running ``sys.executable`` with
interpreter options such as ``-B -c "..."``. In a frozen binary that is ``upii`` itself, so
without ``freeze_support()`` those options reach the command line parser. It has to run before
anything else, and before the slow imports.
"""
import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()

    from upii.cli import app

    app()
