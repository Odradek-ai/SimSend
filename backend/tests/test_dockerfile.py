"""The Docker image's own folders (read as text: the image is built in CI)."""

from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"


def _user_line() -> str:
    text = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")
    return next(line for line in text.splitlines() if "useradd --create-home --uid 1000 app" in line)


def test_image_creates_a_cache_folder_the_app_user_owns():
    """A named volume mounted on /home/app/.cache keeps the downloaded model across rebuilds; Docker creates a
    missing mount folder as root, so the image must create it and give it to the app user."""
    line = _user_line()
    assert "mkdir -p" in line and "/home/app/.cache" in line
    chown = line[line.index("chown -R app:app"):]
    assert "/home/app/.cache" in chown
