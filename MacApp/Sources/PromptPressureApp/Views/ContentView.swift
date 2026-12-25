import SwiftUI
import PromptPressureCore

struct ContentView: View {
    @EnvironmentObject private var store: AppStore
    @EnvironmentObject private var themeStore: ThemeStore
    // The live viewer has its own run list, so it starts without this sidebar.
    @State private var columns: NavigationSplitViewVisibility = .detailOnly

    var body: some View {
        NavigationSplitView(columnVisibility: $columns) {
            SidebarView(selection: $store.selectedSection)
        } detail: {
            Group {
                switch store.selectedSection {
                case .live:
                    LiveRunsView(sidecar: store.sidecar)
                case .run:
                    RunDashboardView()
                case .drift:
                    DriftStudioView()
                case .providers:
                    ProvidersWorkbenchView()
                case .models:
                    ModelsWorkbenchView()
                case .suites:
                    SuitesWorkbenchView()
                case .reports:
                    ReportsWorkbenchView()
                case .plugins:
                    PluginsWorkbenchView()
                case .ollama:
                    OllamaWorkbenchView()
                case .diagnostics:
                    DiagnosticsWorkbenchView()
                case .jobs:
                    JobsWorkbenchView()
                case .history:
                    RunHistoryView()
                case .themes:
                    ThemePickerView()
                case .settings:
                    SettingsView()
                }
            }
            .background(.regularMaterial)
        }
        .toolbar {
            // The viewer starts and stops its own runs.
            if store.selectedSection != .live {
                ToolbarItemGroup {
                    Button {
                        Task { try? await store.refreshAll() }
                    } label: {
                        Label("Refresh", systemImage: "arrow.clockwise")
                    }

                    Button {
                        Task { await store.startRun() }
                    } label: {
                        Label("Run", systemImage: "play.fill")
                    }
                    .disabled(store.isRunning)

                    Button {
                        Task { await store.cancelRun() }
                    } label: {
                        Label("Cancel", systemImage: "stop.fill")
                    }
                    .disabled(!store.isRunning)
                }
            }
        }
        .sheet(item: $store.selectedDocument) { document in
            OutputDocumentView(document: document)
        }
        .tint(themeStore.accentColor)
    }
}
