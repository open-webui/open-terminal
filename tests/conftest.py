import os

# The app refuses to import without an API key; tests authenticate with this one.
os.environ.setdefault("OPEN_TERMINAL_API_KEY", "test-key")
