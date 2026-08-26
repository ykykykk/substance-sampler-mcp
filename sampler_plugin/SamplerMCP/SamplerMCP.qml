import QtQuick
import QtQuick.Controls
import SamplerMCP

import Panels
import Spectrum.Controls
import Spectrum.Style
import Widgets
import Utils

PanelBase {
    id: root

    SamplerMCP {
        id: api
    }

    function refresh() {
        var state = api.status()
        statusLabel.text = "Status: " + state.status
        portLabel.text = "Port: " + state.port
        projectLabel.text = "Project: " + (state.project_path || "Unsaved")
        revisionLabel.text = "Revision: " + state.revision
    }

    Timer {
        interval: 1000
        running: true
        repeat: true
        onTriggered: root.refresh()
    }

    Component.onCompleted: { api.start_server(); root.refresh() }
    Component.onDestruction: api.stop_server()

    PanelContent {
        Column {
            width: parent.width
            spacing: 10

            Heading { text: "Sampler MCP" }
            Label { id: statusLabel }
            Label { id: portLabel }
            Label { id: projectLabel; width: parent.width; elide: Text.ElideMiddle }
            Label { id: revisionLabel }

            Row {
                spacing: 8
                Button {
                    text: "Start"
                    size: Button.Size.Small
                    onClicked: { api.start_server(); root.refresh() }
                }
                Button {
                    text: "Stop"
                    size: Button.Size.Small
                    variant: Button.Variant.Secondary
                    onClicked: { api.stop_server(); root.refresh() }
                }
            }
        }
    }
}
