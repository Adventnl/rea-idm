import Foundation
import SafariServices

@objc(SlipstreamSafariBridge)
final class SlipstreamSafariBridge: NSObject, NSExtensionRequestHandling {
    func beginRequest(with context: NSExtensionContext) {
        func reply(_ data: [String: Any]) {
            let item = NSExtensionItem()
            item.userInfo = [SFExtensionMessageKey: data]
            context.completeRequest(returningItems: [item])
        }

        guard let item = context.inputItems.first as? NSExtensionItem,
              let message = item.userInfo?[SFExtensionMessageKey] as? [String: Any],
              let entries = message["entries"] as? [[String: Any]],
              (1...500).contains(entries.count),
              let body = try? JSONSerialization.data(withJSONObject: ["entries": entries]),
              body.count <= 1024 * 1024 else {
            reply(["error": "Send a list of downloads."])
            return
        }

        let unavailable = ["error": "Start Slipstream and try again."]
        guard let path = Bundle(for: Self.self).object(forInfoDictionaryKey: "SlipstreamRuntime") as? String,
              let runtime = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let info = try? JSONSerialization.jsonObject(with: runtime) as? [String: Any],
              let port = info["port"] as? Int, (1...65535).contains(port),
              let token = info["token"] as? String,
              let url = URL(string: "http://127.0.0.1:\(port)/api/browser") else {
            reply(unavailable)
            return
        }

        var request = URLRequest(url: url, timeoutInterval: 7)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(token, forHTTPHeaderField: "X-Slipstream-Key")
        request.httpBody = body
        let configuration = URLSessionConfiguration.ephemeral
        configuration.connectionProxyDictionary = ["HTTPEnable": 0, "HTTPSEnable": 0, "SOCKSEnable": 0]
        configuration.timeoutIntervalForResource = 8
        let session = URLSession(configuration: configuration)
        session.dataTask(with: request) { data, _, _ in
            defer { session.finishTasksAndInvalidate() }
            guard let data, let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                reply(unavailable)
                return
            }
            reply(result)
        }.resume()
    }
}
