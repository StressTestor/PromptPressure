import AppKit
import PromptPressureCore
import SwiftUI
import WebKit

/// Home screen: the live run viewer the sidecar serves at `/`.
struct LiveRunsView: View {
    @EnvironmentObject private var store: AppStore
    @ObservedObject var sidecar: SidecarProcess

    var body: some View {
        if sidecar.isConnected, let url = sidecar.baseURL {
            ViewerWebView(url: url)
        } else if sidecar.isRunning || store.statusMessage == "Ready" {
            ProgressView("Starting PromptPressure")
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ContentUnavailableView {
                Label("PromptPressure did not start", systemImage: "exclamationmark.triangle")
            } description: {
                Text(store.statusMessage)
            } actions: {
                Button("Try again") {
                    Task { await store.bootstrap() }
                }
            }
        }
    }
}

private struct ViewerWebView: NSViewRepresentable {
    let url: URL

    func makeCoordinator() -> Coordinator {
        Coordinator(home: url)
    }

    func makeNSView(context: Context) -> WKWebView {
        let view = WKWebView(frame: .zero)
        view.navigationDelegate = context.coordinator
        view.uiDelegate = context.coordinator
        view.load(URLRequest(url: url))
        return view
    }

    func updateNSView(_ view: WKWebView, context: Context) {
        // A restarted sidecar can come back on another port.
        guard context.coordinator.home != url else { return }
        context.coordinator.home = url
        view.load(URLRequest(url: url))
    }

    /// Keeps the window on the viewer. Links in model output are untrusted, so
    /// web links open in the browser and anything else is ignored.
    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate {
        var home: URL

        init(home: URL) {
            self.home = home
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
        ) {
            guard navigationAction.targetFrame != nil else {
                decisionHandler(.allow) // a new window; handled below
                return
            }
            if let target = navigationAction.request.url, isViewer(target) {
                decisionHandler(.allow)
            } else {
                openInBrowser(navigationAction)
                decisionHandler(.cancel)
            }
        }

        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            openInBrowser(navigationAction)
            return nil
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            webView.load(URLRequest(url: home))
        }

        private func isViewer(_ url: URL) -> Bool {
            url.scheme == home.scheme && url.host == home.host && url.port == home.port
        }

        private func openInBrowser(_ action: WKNavigationAction) {
            guard action.navigationType == .linkActivated,
                  let url = action.request.url,
                  url.scheme == "https" || url.scheme == "http" else { return }
            NSWorkspace.shared.open(url)
        }
    }
}
