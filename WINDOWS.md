# Windows edition — experimental preview
The same router.py automatically uses native Windows msvcrt byte-range locking
instead of POSIX flock. It is a separate platform implementation, not a
separate incompatible fork. See the Windows installation, client configuration
and limitations in README.md. Use the Python 3.12 virtual environment executable
directly from PowerShell; no script execution-policy changes are required.
Live Bionic/LM Studio inference on Windows has not been verified.
