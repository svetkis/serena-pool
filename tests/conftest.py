import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

if sys.platform != "win32":
    # Прокси использует Win32 API процессов; на других платформах он не импортируется.
    collect_ignore = ["test_proxy.py"]

# Модуль читает SERENA_POOL_DIR при импорте: юнит-тесты не должны трогать ~/.serena.
os.environ["SERENA_POOL_DIR"] = tempfile.mkdtemp(prefix="serena-pool-tests-")
