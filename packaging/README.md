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
- Removal keeps the configuration, the state and the schedule override and
  says so; `apt purge` deletes them (`debian/btrfs-remote-backup.postrm`),
  except the receiver's files on a backup host (`receiver.conf`,
  `retention.conf`).
  RPM has no purge, so there they stay. Snapshots and backups are never
  deleted. With `--no-start`, debhelper adds no stop on removal, hence the
  own `debian/btrfs-remote-backup.prerm`.
- `qasync` is only recommended: the tray falls back to a Qt timer without it.
- No `license` key in `pyproject.toml`, so that the setuptools of Ubuntu
  24.04 (68) still builds it; the packages declare MIT themselves.

## Downloads: nightly builds and releases

The *Packages* workflow publishes the binary packages as GitHub release
assets, which anyone can download without an account:

- every push to `main` replaces the pre-release `nightly` (its tag is
  recreated on the built commit). Its packages are pre-releases of the version
  in the tree, `0.1.0~git<run>.<commit>`, rising with every run: a newer
  nightly build and then the release `0.1.0` install as upgrades;
- a tag `v<version>` creates the release `v<version>` with the packages of
  exactly that version. The build fails if the tag does not match
  `debian/changelog` and the spec.

The `.deb` files carry the distribution they were built on in their name
(`_debian-13`, `_ubuntu-24.04`, `_ubuntu-26.04`). The source packages for OBS are the
`source-*` artifacts of the run.

## A release

1. Raise the version in `pyproject.toml`, `src/btrfs_remote_backup/__init__.py`,
   `debian/changelog` (`dch -v`), the spec (`Version:` and `%changelog`) and
   the applet's `metadata.json`.
   `tests/unit-tests/test_packaging.py` fails while they disagree.
2. Tag the merged commit on `main` (`git tag v0.1.0`) and push the tag. The
   workflow creates the release with the packages.
3. Right after the tag, raise the version in the tree to the next one
   (step 1, e.g. `0.1.1`). Otherwise the nightly builds keep the released
   version and sort below the release.
4. For OBS: from the `source-debian-13` artifact of that run the `.dsc` and
   `.tar.xz`, and the tarball for the spec from the tag
   (`git archive --prefix=btrfs-remote-backup-<version>/`).

## Building locally

```bash
# Debian/Ubuntu
sudo apt install devscripts debhelper dh-python pybuild-plugin-pyproject \
    python3-all python3-setuptools python3-wheel
dpkg-buildpackage -us -uc -b          # the .deb files land in ../
fakeroot debian/rules clean           # remove the build products again

# Fedora
sudo dnf install rpm-build python3-devel pyproject-rpm-macros systemd-rpm-macros
git archive --prefix=btrfs-remote-backup-0.1.0/ \
    -o ~/rpmbuild/SOURCES/btrfs-remote-backup-0.1.0.tar.gz HEAD
rpmbuild -ba packaging/rpm/btrfs-remote-backup.spec
```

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
