import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.components as PlasmaComponents
import org.kde.kirigami as Kirigami

PlasmoidItem {
    id: root

    preferredRepresentation: compactRepresentation
    fullRepresentation: mainRepresentation

    compactRepresentation: Kirigami.Icon {
        source: "document-save-symbolic"
        active: mouseArea.containsMouse
        MouseArea {
            id: mouseArea
            anchors.fill: parent
            onClicked: root.expanded = !root.expanded
        }
    }

    mainRepresentation: ColumnLayout {
        spacing: Kirigami.Units.smallSpacing

        PlasmaComponents.Label {
            text: "Btrfs Remote Backup"
            font.bold: true
        }

        PlasmaComponents.Button {
            text: i18nd("btrfs-remote-backup", "Back Up Now")
            icon.name: "document-save-symbolic"
        }

        PlasmaComponents.Button {
            text: i18nd("btrfs-remote-backup", "Restore Files…")
            icon.name: "document-open-symbolic"
        }
    }
}
