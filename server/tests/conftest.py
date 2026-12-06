"""Server unit tests: no pipeline, no network. Settings point at a temporary data dir."""

import os
import tempfile

os.environ.setdefault("RT_DATA_DIR", tempfile.mkdtemp(prefix="rt-server-test-"))
