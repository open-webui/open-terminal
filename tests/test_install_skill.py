import os

from open_terminal.tunnel import install_skill


def test_install_skill_skips_unreadable_folder(tmp_path):
    home = tmp_path / "home"
    claude = home / ".claude"
    (claude / "skills").mkdir(parents=True)
    os.chmod(claude, 0)
    try:
        install_skill(str(home))
    finally:
        os.chmod(claude, 0o700)

    assert (home / ".agents" / "skills" / "owui").is_symlink()
    assert (home / ".codex" / "skills" / "owui").is_symlink()
    assert not (claude / "skills" / "owui").exists()
