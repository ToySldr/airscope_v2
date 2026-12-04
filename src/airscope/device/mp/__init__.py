"""Multi-core RX: one worker process per USB adapter.

Python's GIL serializes bytecode in a single process, so the only way to put airscope's
CPU-heavy 802.11 parsing on more than one core is to run it in separate processes. This
package splits the pipeline **below** ``WlanInterface``: each physical card is driven by its
own worker process (``worker.py``), which does that card's USB I/O and frame parsing and
streams the resulting pure-data ``Packet`` objects back to the main process over a queue. The
main process sees a ``RemoteDriverProxy`` (``proxy.py``) that behaves like any other
``Driver``, so ``WlanArray``/``WlanSink``/UI are unchanged.

Off by default; enabled by the ``AIRSCOPE_MULTICORE`` env var / ``--multicore`` flag. The
single-process path remains the fallback.
"""
