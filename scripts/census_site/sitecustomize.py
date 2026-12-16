"""Starts the M4 census recorder in every Python process that has
``MATVIEW_CENSUS_DIR`` set and this directory on ``PYTHONPATH`` (see
``m4_census.py``). Importing matview is left to the test; the recorder patches
it when it is first imported."""

import os
import sys

if os.environ.get("MATVIEW_CENSUS_DIR"):
    _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sys.path.insert(0, _root)
    try:
        import m4_census

        m4_census.install_from_env()
    finally:
        sys.path.remove(_root)
