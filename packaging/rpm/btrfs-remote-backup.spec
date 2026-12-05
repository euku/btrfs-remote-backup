Name:           btrfs-remote-backup
Version:        0.1.1
Release:        1%{?dist}
Summary:        Incremental Btrfs backups to a remote host or disk

License:        MIT
URL:            https://github.com/euku/btrfs-remote-backup
# A tarball of the source tree with the top directory %%{name}-%%{version};
# OBS fetches it from the release tag, CI creates it with git archive.
Source0:        %{name}-%{version}.tar.gz

BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  pyproject-rpm-macros
BuildRequires:  systemd-rpm-macros

Requires:       btrfs-progs
Requires:       dbus
Requires:       openssh-clients
Requires:       polkit
Requires:       python3-dbus-fast >= 2.21
# zstd: compressed transfer, rsync: permission-preserving restores,
# pv: bandwidth limiting
Recommends:     libnotify
Recommends:     rsync
Recommends:     zstd
Suggests:       pv
Suggests:       %{name}-gui
%{?systemd_requires}

%description
Takes read-only snapshots of Btrfs subvolumes and sends them with btrfs
send/receive to a remote host over SSH or to a locally attached Btrfs disk.
Only changed blocks are transferred after the first backup, and old snapshots
are thinned automatically (hourly, daily, weekly, monthly, yearly).

This package contains the background service, its systemd timer and the
command-line interface.

%package gui
Summary:        KDE tray applet for %{name}
Requires:       %{name} = %{version}-%{release}
Requires:       python3-pyqt6 >= 6.5
Recommends:     python3-qasync

%description gui
The system-tray applet for KDE Plasma with status, one-click backup, restore
browser, setup wizard and settings, the Plasma widget, desktop notifications
and the "Restore previous versions" entry in Dolphin's context menu.

%prep
%autosetup

%generate_buildrequires
# -R: runtime dependencies are declared above; the build does not run them.
%pyproject_buildrequires -R

%build
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files btrfs_remote_backup

install -Dm644 -t %{buildroot}%{_unitdir} \
    data/systemd/btrfs-remote-backup-daemon.service \
    data/systemd/btrfs-remote-backup.service \
    data/systemd/btrfs-remote-backup.timer
install -Dm644 data/tmpfiles/btrfs-remote-backup.conf \
    %{buildroot}%{_tmpfilesdir}/btrfs-remote-backup.conf
install -Dm644 -t %{buildroot}%{_datadir}/dbus-1/system.d \
    data/dbus/io.github.euku.BtrfsRemoteBackup1.conf
install -Dm644 -t %{buildroot}%{_datadir}/polkit-1/actions \
    data/polkit/io.github.euku.btrfsremotebackup.policy

install -Dm644 -t %{buildroot}%{_datadir}/applications \
    data/applications/io.github.euku.BtrfsRemoteBackup.desktop
install -Dm644 -t %{buildroot}%{_sysconfdir}/xdg/autostart \
    data/applications/io.github.euku.BtrfsRemoteBackup.desktop
install -Dm644 -t %{buildroot}%{_datadir}/knotifications6 \
    data/notifyrc/btrfs-remote-backup.notifyrc
install -Dm644 -t %{buildroot}%{_datadir}/kio/servicemenus \
    data/servicemenus/btrfs-remote-backup-restore.desktop
# Created by tmpfiles; listed below so that the package owns them.
install -d %{buildroot}%{_sysconfdir}/%{name} \
    %{buildroot}%{_sharedstatedir}/%{name} \
    %{buildroot}%{_sysconfdir}/systemd/system/btrfs-remote-backup.timer.d
mkdir -p %{buildroot}%{_datadir}/plasma/plasmoids
cp -r data/plasma/plasmoids/io.github.euku.btrfsremotebackup \
    %{buildroot}%{_datadir}/plasma/plasmoids/

%post
%tmpfiles_create %{name}.conf
# Presets leave the units disabled: the administrator enables the daemon once
# a destination is set up, and the daemon enables the timer itself.
%systemd_post btrfs-remote-backup-daemon.service btrfs-remote-backup.service btrfs-remote-backup.timer

%preun
%systemd_preun btrfs-remote-backup-daemon.service btrfs-remote-backup.service btrfs-remote-backup.timer

%postun
# A running daemon would keep the old code while its modules are replaced on
# disk; a backup it was running is recovered on the next run.
%systemd_postun_with_restart btrfs-remote-backup-daemon.service
%systemd_postun btrfs-remote-backup.service btrfs-remote-backup.timer
# RPM has no purge: on removal the configuration, the state and the schedule
# stay, and backups are never deleted.
if [ $1 -eq 0 ]; then
    cat >&2 <<'EOF'
btrfs-remote-backup was removed. Kept: the configuration
(/etc/btrfs-remote-backup), the state with the SSH key
(/var/lib/btrfs-remote-backup) and the schedule
(/etc/systemd/system/btrfs-remote-backup.timer.d). Delete them by hand if no
longer needed. Local snapshots and backups are never deleted.
EOF
fi

%files -f %{pyproject_files}
%license LICENSE
%doc README.md docs/bare-metal-restore.md
%{_bindir}/btrfs-remote-backup
%{_bindir}/btrfs-remote-backup-daemon
%{_datadir}/btrfs-remote-backup/
%lang(de) %{_datadir}/locale/de/LC_MESSAGES/btrfs-remote-backup.mo
%{_unitdir}/btrfs-remote-backup-daemon.service
%{_unitdir}/btrfs-remote-backup.service
%{_unitdir}/btrfs-remote-backup.timer
%{_tmpfilesdir}/btrfs-remote-backup.conf
%ghost %dir %{_sysconfdir}/%{name}
%ghost %dir %{_sharedstatedir}/%{name}
%ghost %dir %{_sysconfdir}/systemd/system/btrfs-remote-backup.timer.d
%{_datadir}/dbus-1/system.d/io.github.euku.BtrfsRemoteBackup1.conf
%{_datadir}/polkit-1/actions/io.github.euku.btrfsremotebackup.policy

%files gui
%{_bindir}/btrfs-remote-backup-tray
%{_datadir}/applications/io.github.euku.BtrfsRemoteBackup.desktop
%config(noreplace) %{_sysconfdir}/xdg/autostart/io.github.euku.BtrfsRemoteBackup.desktop
%{_datadir}/knotifications6/btrfs-remote-backup.notifyrc
%{_datadir}/kio/servicemenus/btrfs-remote-backup-restore.desktop
%{_datadir}/plasma/plasmoids/io.github.euku.btrfsremotebackup/

%changelog
* Sat Dec 05 2026 euku <5431039+euku@users.noreply.github.com> - 0.1.1-1
- Development towards 0.1.1.

* Sat Dec 05 2026 euku <5431039+euku@users.noreply.github.com> - 0.1.0-1
- Initial release.
