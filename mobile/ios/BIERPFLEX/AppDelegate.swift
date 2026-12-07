import UIKit
import WebKit

@main
class AppDelegate: UIResponder, UIApplicationDelegate {
    func application(_ application: UIApplication, didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?) -> Bool { true }
    func application(_ application: UIApplication, configurationForConnecting connectingSceneSession: UISceneSession, options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        let config = UISceneConfiguration(name: "Default Configuration", sessionRole: connectingSceneSession.role)
        config.delegateClass = SceneDelegate.self
        return config
    }
}

class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options connectionOptions: UIScene.ConnectionOptions) {
        guard let ws = scene as? UIWindowScene else { return }
        let w = UIWindow(windowScene: ws)
        w.rootViewController = WebViewController()
        window = w
        w.makeKeyAndVisible()
    }
}

final class WebViewController: UIViewController, WKNavigationDelegate, WKUIDelegate {
    private let appURL = URL(string: "https://erpflex-production.up.railway.app/mobile")!
    private lazy var webView: WKWebView = {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        cfg.allowsInlineMediaPlayback = true
        cfg.applicationNameForUserAgent = "BI-ERPFLEX-App/1.3.93 iOS"
        let w = WKWebView(frame: .zero, configuration: cfg)
        w.navigationDelegate = self
        w.uiDelegate = self
        w.allowsBackForwardNavigationGestures = true
        w.translatesAutoresizingMaskIntoConstraints = false
        return w
    }()

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = UIColor(red: 17/255, green: 27/255, blue: 43/255, alpha: 1)
        view.addSubview(webView)
        NSLayoutConstraint.activate([
            webView.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            webView.topAnchor.constraint(equalTo: view.topAnchor),
            webView.bottomAnchor.constraint(equalTo: view.bottomAnchor)
        ])
        webView.load(URLRequest(url: appURL, cachePolicy: .reloadRevalidatingCacheData))
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { decisionHandler(.cancel); return }
        let scheme = (url.scheme ?? "").lowercased()
        if ["waze", "maps", "geo", "googlemaps"].contains(scheme) {
            UIApplication.shared.open(url); decisionHandler(.cancel); return
        }
        if ["http", "https"].contains(scheme) {
            if url.host == "erpflex-production.up.railway.app" { decisionHandler(.allow) }
            else { UIApplication.shared.open(url); decisionHandler(.cancel) }
            return
        }
        if UIApplication.shared.canOpenURL(url) { UIApplication.shared.open(url); decisionHandler(.cancel) }
        else { decisionHandler(.allow) }
    }

    @available(iOS 15.0, *)
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType, decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        if origin.host == "erpflex-production.up.railway.app" { decisionHandler(.grant) } else { decisionHandler(.prompt) }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { showConnectionError() }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { showConnectionError() }

    private func showConnectionError() {
        guard presentedViewController == nil else { return }
        let a = UIAlertController(title: "Sem conexão", message: "Não foi possível acessar o BI ERPFLEX. Verifique sua internet.", preferredStyle: .alert)
        a.addAction(UIAlertAction(title: "Tentar novamente", style: .default) { [weak self] _ in if let u=self?.appURL { self?.webView.load(URLRequest(url:u)) } })
        present(a, animated: true)
    }
}
