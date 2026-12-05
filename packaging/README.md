# Packaging

| Distribution family | Files | Packages |
|---|---|---|
| Debian, Ubuntu | `debian/` (debhelper 13, pybuild, source format `3.0 (native)`) | `btrfs-remote-backup`, `btrfs-remote-backup-gui` |
| Fedora | `packaging/rpm/btrfs-remote-backup.spec` (`%pyproject_*` macros) | `btrfs-remote-backup`, `btrfs-remote-backup-gui` |

Shared by both: `data/tmpfiles/btrfs-remote-backup.conf` creates the
directories the daemon unit may write to. `packaging/check-installed.sh` is
the smoke test the *Packages* workflow runs after installing the packages.

Decisions:

- Installation enables and starts nothing. The administrator enables the
  daemon after setup, and the daemon enables the timer itself.
- Upgrades restart a running daemon (`try-restart`), so it never keeps
  running old code whose modules have been replaced on disk. An interrupted
  backup is recovered on the next run. `install.sh` does not restart, it only
  prints a reminder.
- `qasync` is only recommended: the tray falls back to a Qt timer without it.
- No `license` key in `pyproject.toml`, so that the setuptools of Ubuntu
  24.04 (68) still builds it; the packages declare MIT themselves.

## A release

1. Raise the version in `pyproject.toml`, `debian/changelog` (`dch -v`), the
   spec (`Version:` and `%changelog`) and the applet's `metadata.json`.
   `tests/unit-tests/test_packaging.py` fails while they disagree.
2. Tag the commit (`v0.1.0`) and push the tag.
3. Take the source files from the *Packages* run of that commit: from a
   `deb-*` artifact the `.dsc` and `.tar.xz`, and from the tag the tarball
   for the spec (`git archive --prefix=btrfs-remote-backup-<version>/`).

## Open Build Service (OBS)

OBS (build.opensuse.org) builds and signs packages for Debian, Ubuntu,
Fedora, openSUSE and Arch from one package and serves them as package
repositories that users add once. Setting it up needs an account, so it is a
manual step:

1. Create an account; your home project is `home:<user>`.
2. In it, create the package `btrfs-remote-backup` and add the repositories,
   for example `Debian_13`, `xUbuntu_24.04`, `xUbuntu_26.04` and
   `Fedora_43` (*Repositories → Add from a distribution*).
3. Upload the sources with `osc`:

   ```bash
   osc checkout home:<user> btrfs-remote-backup
   cd home:<user>/btrfs-remote-backup
   cp /path/to/btrfs-remote-backup_<version>.dsc \
      /path/to/btrfs-remote-backup_<version>.tar.xz \
      /path/to/btrfs-remote-backup-<version>.tar.gz \
      <checkout>/packaging/rpm/btrfs-remote-backup.spec .
   osc addremove && osc commit -m "<version>"
   ```

   OBS uses the `.dsc` for the Debian and Ubuntu repositories and the spec
   for Fedora.
4. The *Download package* page of the package then shows users how to add
   the repository for their distribution.

Not yet covered: openSUSE (other package names, e.g. `python3-PyQt6`, and
its own Python macros), an Arch `PKGBUILD` (for OBS or the AUR), and an
automatic upload from CI with an OBS token.
