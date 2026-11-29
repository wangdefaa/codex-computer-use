import Foundation

/// Chinese when the user's first language is Chinese, English otherwise.
enum L10n {
    static let chinese: Bool = (Locale.preferredLanguages.first ?? "").hasPrefix("zh")
}

func L(_ zh: String, _ en: String) -> String { L10n.chinese ? zh : en }
