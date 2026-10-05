from pathlib import Path

from btrfs_remote_backup.gui.wizard_presenter import WizardPresenter, WizardState


def test_wizard_navigation_and_validation():
    state = WizardState(
        detected_sources=[{"subvolume": Path("/"), "name": "root", "enabled": True}],
        dest_type="ssh",
        dest_host="backup.example.com",
        dest_path="/mnt/backup-disk",
        admin_target="admin@backup.example.com",
    )
    presenter = WizardPresenter(state)

    assert presenter.current_step() == 0
    ok, _ = presenter.can_advance()
    assert ok
    assert presenter.next_step()

    # Step 1: Choose What
    assert presenter.current_step() == 1
    ok, _ = presenter.can_advance()
    assert ok
    assert presenter.next_step()

    # Step 2: Choose Where
    assert presenter.current_step() == 2
    ok, _ = presenter.can_advance()
    assert ok
    assert presenter.next_step()

    # Step 3: Access
    assert presenter.current_step() == 3
    ok, _ = presenter.can_advance()
    assert ok
    assert presenter.next_step()

    # Step 4: Schedule
    assert presenter.current_step() == 4
    ok, _ = presenter.can_advance()
    assert ok
    assert presenter.next_step()

    # Step 5: Summary
    assert presenter.current_step() == 5
    assert not presenter.next_step()  # Last step

    # Backwards navigation
    assert presenter.prev_step()
    assert presenter.current_step() == 4


def test_wizard_build_config_dict():
    state = WizardState(
        detected_sources=[
            {"subvolume": Path("/"), "name": "root", "enabled": True},
            {"subvolume": Path("/home"), "name": "home", "enabled": False},
        ],
        dest_type="ssh",
        dest_host="backup.example.com",
        dest_port=22,
        dest_user="backupuser",
        dest_path="/mnt/backups",
        selected_preset="conservative",
    )
    presenter = WizardPresenter(state)
    cfg_dict = presenter.build_config_dict()

    assert cfg_dict["version"] == 2
    assert len(cfg_dict["sources"]) == 1
    assert cfg_dict["destination"]["host"] == "backup.example.com"
    assert cfg_dict["retention"]["keep_yearly"] == 5


def test_wizard_validation_failures():
    # No enabled sources
    state = WizardState(
        detected_sources=[{"subvolume": Path("/"), "name": "root", "enabled": False}],
        step=1,
    )
    presenter = WizardPresenter(state)
    ok, msg = presenter.can_advance()
    assert not ok
    assert "At least one source" in msg

    # Missing destination host for SSH
    state.step = 2
    state.dest_type = "ssh"
    state.dest_host = ""
    ok, msg = presenter.can_advance()
    assert not ok
    assert "host is required" in msg
