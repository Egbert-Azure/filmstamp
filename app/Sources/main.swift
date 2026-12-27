// Filmstamp.app — a SwiftUI front end for the filmstamp command line tool.
//
// The app contains no stamping logic. It runs the repo's `filmstamp` launcher (which uses the
// repo's own virtualenv), so the CLI and the app can never disagree, and shows what the tool
// reports.
//
//   Positives      colour rolls only, before Stamp: moves SmartConvert's TIFFs from their
//                  subfolder into the roll folder as <master>-positive.tif. Same gate as
//                  Write: the dry run runs by itself, Move waits for it.
//   Stamp          type R## or drop the export zip / roll folder. The check (dry run) runs by
//                  itself; Write stays disabled until a check has passed for exactly these
//                  inputs, and disables again the moment an input changes.
//   Contact sheet  R##.pdf for the binder.
//   Fill           rolls already in Lightroom: adds missing tags. Same gate: the dry run runs
//                  by itself, Write waits for it.
//   Settings       roll-profile.toml as text, validated by the tool before it is saved.

import SwiftUI
import AppKit
import WebKit
import PDFKit

// MARK: - Running the tool

struct RunResult {
    var out: String
    var err: String
    var status: Int32
}

private final class Collector: @unchecked Sendable {
    private let lock = NSLock()
    private var data = Data()
    func add(_ d: Data) { lock.lock(); data.append(d); lock.unlock() }
    var text: String { lock.lock(); defer { lock.unlock() }; return String(decoding: data, as: UTF8.self) }
}

let repoChanged = Notification.Name("filmstamp.repoChanged")

enum Tool {
    static let defaultsKey = "repoPath"
    // A GUI app starts with a bare PATH; the tool needs exiftool (Homebrew) and sips.
    static let searchPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

    static var repo: URL {
        get {
            if let p = ProcessInfo.processInfo.environment["FILMSTAMP_REPO"] { return URL(fileURLWithPath: p) }
            if let p = UserDefaults.standard.string(forKey: defaultsKey) { return URL(fileURLWithPath: p) }
            return FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent("Developer/filmstamp")
        }
        set {
            UserDefaults.standard.set(newValue.path, forKey: defaultsKey)
            NotificationCenter.default.post(name: repoChanged, object: nil)
        }
    }
    static var launcher: URL { repo.appendingPathComponent("filmstamp") }
    /// The same file the tool picks: one beside it if present, else the user's own.
    static var profile: URL {
        let local = repo.appendingPathComponent("roll-profile.toml")
        if FileManager.default.fileExists(atPath: local.path) { return local }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/filmstamp/roll-profile.toml")
    }
    static var exampleProfile: URL { repo.appendingPathComponent("roll-profile.example.toml") }

    /// What is missing, in words the operator can act on. Empty means ready.
    static func problems() -> [String] {
        let fm = FileManager.default
        var found: [String] = []
        if !fm.isExecutableFile(atPath: launcher.path) {
            found.append("The filmstamp tool was not found at \(repo.path). Use “Locate filmstamp folder…”.")
        } else if !fm.isExecutableFile(atPath: repo.appendingPathComponent(".venv/bin/python").path) {
            found.append("The tool's virtualenv is missing at \(repo.path)/.venv — create it in that folder with Python 3.11 or newer, e.g.: python3.14 -m venv .venv && .venv/bin/pip install jinja2 timezonefinder pillow reverse_geocoder")
        }
        let exiftool = ["/opt/homebrew/bin/exiftool", "/usr/local/bin/exiftool", "/usr/bin/exiftool"]
        if !exiftool.contains(where: { fm.isExecutableFile(atPath: $0) }) {
            found.append("ExifTool is not installed. In Terminal: brew install exiftool")
        }
        return found
    }

    /// `progress` gets the download notice while the tool is still running, then `nil`
    /// when the download is done.
    static func run(_ args: [String], progress: (@MainActor @Sendable (String?) -> Void)? = nil) async -> RunResult {
        await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .userInitiated).async {
                let p = Process()
                p.executableURL = launcher
                p.arguments = args
                // The tool looks for ./roll-profile.toml first; pin the folder, so the profile
                // never depends on where the app happened to be started.
                p.currentDirectoryURL = repo
                var env = ProcessInfo.processInfo.environment
                env["PATH"] = searchPath
                env["PYTHONUNBUFFERED"] = "1"
                p.environment = env
                let outPipe = Pipe(), errPipe = Pipe()
                p.standardOutput = outPipe
                p.standardError = errPipe
                let out = Collector(), err = Collector()
                do { try p.run() } catch {
                    cont.resume(returning: RunResult(out: "", err: "Could not start \(launcher.path): \(error.localizedDescription)", status: -1))
                    return
                }
                // The parent must close its copy of the write ends, or the reads never see EOF.
                try? outPipe.fileHandleForWriting.close()
                try? errPipe.fileHandleForWriting.close()
                // Each pipe is read to EOF on its own thread (so neither can fill up and stall
                // the tool), and only then do we collect the exit status.
                let group = DispatchGroup()
                for (pipe, sink) in [(outPipe, out), (errPipe, err)] {
                    group.enter()
                    DispatchQueue.global(qos: .userInitiated).async {
                        var downloading = false
                        while true {
                            let chunk = pipe.fileHandleForReading.availableData
                            if chunk.isEmpty { break }
                            sink.add(chunk)
                            guard let progress, sink === out else { continue }
                            let text = sink.text
                            let notice = firstMatch(#"^(Downloading \d+ file\(s\) from the NAS…)$"#, in: text)
                            let now = notice != nil && !text.contains("Download complete.")
                            if now != downloading {
                                downloading = now
                                DispatchQueue.main.async { progress(now ? notice : nil) }
                            }
                        }
                        group.leave()
                    }
                }
                group.wait()
                p.waitUntilExit()
                cont.resume(returning: RunResult(out: out.text, err: err.text, status: p.terminationStatus))
            }
        }
    }
}

// MARK: - Film log

/// The film log app named in the settings. It sets the wording only: the tool reads the
/// exports of either app.
@MainActor
final class FilmLog: ObservableObject {
    static let shared = FilmLog()
    @Published var id = "afilm"
    var name: String { id == "exifnotes" ? "Exif Notes" : "afilm" }
    var rollHint: String { "Type a roll number like R49, or drop the \(name) zip or the roll folder." }

    func load() async {
        let r = await Tool.run(["settings"])
        guard r.status == 0, let data = r.out.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        use(obj["general"] as? [String: String] ?? [:])
    }

    func use(_ general: [String: String]) {
        let new = general["film_log"] ?? "afilm"
        if new != id { id = new }
    }
}

// MARK: - Small helpers

struct Resolved {
    var roll: String
    var export: String?        // for Stamp
    var fillExport: String?    // for Fill: also the copy kept beside the scans
    var sheetExport: String?   // for the contact sheet, when the scans lack something
    var bothFormats: Bool      // the roll has an afilm and an Exif Notes export
    var scanFolder: String?
    var noExport: Bool
    var errors: [String]
}

func firstMatch(_ pattern: String, in text: String, options: NSRegularExpression.Options = [.anchorsMatchLines]) -> String? {
    guard let re = try? NSRegularExpression(pattern: pattern, options: options),
          let m = re.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)),
          m.numberOfRanges > 1, let r = Range(m.range(at: 1), in: text) else { return nil }
    return String(text[r])
}

func matches(_ pattern: String, in text: String) -> [String] {
    guard let re = try? NSRegularExpression(pattern: pattern, options: [.anchorsMatchLines]) else { return [] }
    return re.matches(in: text, range: NSRange(text.startIndex..., in: text)).compactMap {
        guard $0.numberOfRanges > 1, let r = Range($0.range(at: 1), in: text) else { return nil }
        return String(text[r])
    }
}

func isShorthand(_ s: String) -> Bool {
    s.range(of: #"^[Rr]\d+$"#, options: .regularExpression) != nil
}

struct LensOption: Hashable { let key: String; let model: String }

func loadLenses() async -> [LensOption] {
    let r = await Tool.run(["lenses"])
    guard r.status == 0, let data = r.out.data(using: .utf8),
          let rows = try? JSONSerialization.jsonObject(with: data) as? [[String: String]] else { return [] }
    return rows.compactMap { row in
        guard let k = row["key"] else { return nil }
        return LensOption(key: k, model: row["model"] ?? k)
    }
}

/// A typed value in the film log the tool cannot read, and what the operator types instead.
struct BadValue: Identifiable {
    let frame: Int
    let kind: String   // "shutter" or "aperture"
    let found: String
    var fix = ""
    var id: String { "\(frame):\(kind)" }
}

func badValues(in text: String) -> [BadValue] {
    guard let re = try? NSRegularExpression(pattern: #"Frame (\d+): (shutter speed|aperture) (.+) is not readable\."#) else { return [] }
    return re.matches(in: text, range: NSRange(text.startIndex..., in: text)).compactMap { m in
        func group(_ i: Int) -> String { Range(m.range(at: i), in: text).map { String(text[$0]) } ?? "" }
        guard let frame = Int(group(1)) else { return nil }
        return BadValue(frame: frame, kind: group(2) == "aperture" ? "aperture" : "shutter", found: group(3))
    }
}

/// Saves the typed values into the export. Returns the tool's complaint, or nil when saved.
func correctExport(_ export: String, _ values: [BadValue]) async -> String? {
    let r = await Tool.run(["correct", export] + values.map { "\($0.id)=\($0.fix.trimmingCharacters(in: .whitespaces))" })
    return r.status == 0 ? nil : r.err.trimmingCharacters(in: .whitespacesAndNewlines)
}

struct BadValuesForm: View {
    @Binding var values: [BadValue]
    let save: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach($values) { $v in
                HStack {
                    Text("Frame \(v.frame): \(v.kind == "shutter" ? "shutter speed" : "aperture") is \(v.found). It should be:")
                    TextField(v.kind == "shutter" ? "1/125" : "f/8", text: $v.fix)
                        .textFieldStyle(.roundedBorder).frame(width: 90)
                }
            }
            if values.contains(where: { $0.kind == "shutter" }) {
                Text("Write seconds with a quote: 4\" or 0.5\".").font(.caption).foregroundStyle(.secondary)
            }
            HStack {
                Button("Save and check again", action: save)
                    .disabled(values.contains { $0.fix.trimmingCharacters(in: .whitespaces).isEmpty })
                Text("Saved in the export; the original is kept beside it.")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }
}

// MARK: - First run, and gear a log names that the settings do not have

struct UnknownGear: Equatable {
    enum Kind { case camera, lens }
    let kind: Kind
    let name: String   // as the film log has it
}

func unknownGear(in text: String) -> UnknownGear? {
    let patterns: [(UnknownGear.Kind, String)] = [
        (.camera, #"Unresolved camera ['"](.*)['"] \(normalised"#),
        (.lens, #"Unresolved lens ['"](.*)['"] \(normalised"#),
        (.lens, #"unknown lens ['"](.*)['"]; lens tags not written"#),
    ]
    for (kind, pattern) in patterns {
        if let name = firstMatch(pattern, in: text) { return UnknownGear(kind: kind, name: name) }
    }
    return nil
}

@MainActor
final class GearFormModel: ObservableObject {
    @Published var make = ""
    @Published var model = ""
    @Published var format = "6x6"
    @Published var bodySerial = ""
    @Published var fixedLens = false
    @Published var lensModel = ""
    @Published var lensMake = ""
    @Published var focal = ""
    @Published var lensSerial = ""
    @Published var sameAs = ""
    @Published var lenses: [LensOption] = []
    @Published var problem = ""
    @Published var busy = false

    /// The options that are filled in.
    private func options(_ pairs: [(String, String)]) -> [String] {
        pairs.flatMap { flag, value -> [String] in
            let v = value.trimmingCharacters(in: .whitespaces)
            return v.isEmpty ? [] : [flag, v]
        }
    }

    func save(_ gear: UnknownGear) async -> Bool {
        busy = true; defer { busy = false }
        let lensDetails = [("--lens-serial", lensSerial)]
        var args: [String]
        switch gear.kind {
        case .camera:
            args = ["add-camera", gear.name] + options([
                ("--make", make), ("--model", model), ("--film-format", format), ("--body-serial", bodySerial),
                ("--lens-model", lensModel), ("--lens-make", lensMake), ("--focal-length", focal)] + lensDetails)
            if fixedLens { args.append("--fixed-lens") }
        case .lens:
            args = ["add-lens", gear.name] + (sameAs.isEmpty
                ? options([("--model", lensModel), ("--make", lensMake), ("--focal-length", focal)] + lensDetails)
                : ["--same-as", sameAs])
        }
        let r = await Tool.run(args)
        problem = r.status == 0 ? "" : r.err.trimmingCharacters(in: .whitespacesAndNewlines)
        return r.status == 0
    }
}

struct GearForm: View {
    let gear: UnknownGear
    let added: () -> Void
    @StateObject private var m = GearFormModel()

    private var ready: Bool {
        switch gear.kind {
        case .camera: return !m.make.isEmpty && !m.model.isEmpty && (!m.fixedLens || !m.lensModel.isEmpty)
        case .lens: return !m.sameAs.isEmpty || !m.lensModel.isEmpty
        }
    }

    private func field(_ label: String, _ text: Binding<String>, _ hint: String, width: CGFloat = 170) -> some View {
        HStack(spacing: 4) {
            Text(label)
            TextField(hint, text: text).textFieldStyle(.roundedBorder).frame(width: width)
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(gear.kind == .camera ? "New camera “\(gear.name)” in the log" : "New lens “\(gear.name)” in the log")
                .font(.headline)
            if gear.kind == .camera {
                HStack {
                    field("Make", $m.make, "Zeiss Ikon")
                    field("Model", $m.model, "Ikonta 521/2")
                    Picker("Film format", selection: $m.format) {
                        ForEach(filmFormats, id: \.self) { Text($0).tag($0) }
                    }.frame(width: 190)
                }
                HStack {
                    field("Body serial", $m.bodySerial, "optional", width: 120)
                    Toggle("The lens cannot be changed", isOn: $m.fixedLens)
                }
            } else if !m.lenses.isEmpty {
                Picker("Another spelling of", selection: $m.sameAs) {
                    Text("No, it is a new lens").tag("")
                    ForEach(m.lenses, id: \.key) { Text($0.model).tag($0.key) }
                }.frame(width: 420)
            }
            if gear.kind == .camera || m.sameAs.isEmpty {
                HStack {
                    field(gear.kind == .lens ? "Lens" : m.fixedLens ? "Its lens" : "Usual lens",
                          $m.lensModel, "Tessar 105mm f/4.5", width: 200)
                    field("Maker", $m.lensMake, "optional", width: 130)
                    field("mm", $m.focal, "105", width: 60)
                    field("Serial", $m.lensSerial, "optional", width: 100)
                }
            }
            HStack {
                Button("Add and check again") { Task { if await m.save(gear) { added() } } }
                    .disabled(!ready || m.busy)
                Text("Added to your settings file.").font(.caption).foregroundStyle(.secondary)
            }
            if !m.problem.isEmpty { Banner(kind: .error, text: m.problem) }
        }
        .task { m.lenses = await loadLenses() }
    }
}

@MainActor
final class SetupModel: ObservableObject {
    @Published var photos = ""
    @Published var downloads = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Downloads").path
    @Published var artist = NSFullUserName()
    @Published var copyright = "© {year} \(NSFullUserName())"
    @Published var problem = ""

    func choose(_ path: ReferenceWritableKeyPath<SetupModel, String>) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        if panel.runModal() == .OK, let url = panel.url { self[keyPath: path] = url.path }
    }

    func create() async -> Bool {
        let r = await Tool.run(["setup", "--photos", photos, "--downloads", downloads,
                                "--artist", artist, "--copyright", copyright])
        problem = r.status == 0 ? "" : r.err.trimmingCharacters(in: .whitespacesAndNewlines)
        return r.status == 0
    }
}

let copyrightHint = "{year} becomes the year the frame was taken."

struct SetupView: View {
    let done: () -> Void
    @StateObject private var m = SetupModel()

    private func folder(_ label: String, _ path: ReferenceWritableKeyPath<SetupModel, String>, _ value: String) -> some View {
        HStack {
            Text(label).frame(width: 130, alignment: .leading)
            Button("Choose…") { m.choose(path) }
            Text(value.isEmpty ? "not chosen" : value).font(.system(.callout, design: .monospaced))
                .foregroundStyle(value.isEmpty ? Color.secondary : Color.primary).lineLimit(1).truncationMode(.middle)
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Set up filmstamp").font(.title2.bold())
            Text("Four answers, once. Cameras and lenses are asked for when a roll first names them.")
                .foregroundStyle(.secondary)
            folder("Scans folder", \.photos, m.photos)
            folder("Film log exports", \.downloads, m.downloads)
            HStack { Text("Your name").frame(width: 130, alignment: .leading)
                TextField("", text: $m.artist).textFieldStyle(.roundedBorder).frame(width: 300) }
            HStack { Text("Copyright").frame(width: 130, alignment: .leading)
                TextField("", text: $m.copyright).textFieldStyle(.roundedBorder).frame(width: 300)
                Text(copyrightHint).font(.caption).foregroundStyle(.secondary) }
            Button("Create my settings") { Task { if await m.create() { done() } } }
                .buttonStyle(.borderedProminent)
                .disabled(m.photos.isEmpty || m.downloads.isEmpty || m.artist.isEmpty)
            if !m.problem.isEmpty { Banner(kind: .error, text: m.problem) }
            Text("filmstamp only ever writes to files under the scans folder. Settings are kept in \(Tool.profile.path).")
                .font(.caption).foregroundStyle(.secondary)
            Spacer()
        }
        .padding(24)
    }
}

struct CameraOption: Hashable { let key: String; let label: String; let fixedLens: Bool }
struct FilmOption: Hashable { let key: String; let label: String }

func loadGear() async -> (cameras: [CameraOption], films: [FilmOption]) {
    let r = await Tool.run(["gear"])
    guard r.status == 0, let data = r.out.data(using: .utf8),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return ([], []) }
    let cameras = (obj["cameras"] as? [[String: Any]] ?? []).compactMap { row -> CameraOption? in
        guard let k = row["key"] as? String else { return nil }
        return CameraOption(key: k, label: row["label"] as? String ?? k, fixedLens: row["fixed_lens"] as? Bool ?? false)
    }
    let films = (obj["films"] as? [[String: Any]] ?? []).compactMap { row -> FilmOption? in
        guard let k = row["key"] as? String else { return nil }
        return FilmOption(key: k, label: row["label"] as? String ?? k)
    }
    return (cameras, films)
}

/// `dropped` is an export given by hand; it counts when the tool looks for both formats.
func resolveRoll(_ roll: String, dropped: String? = nil) async -> Resolved? {
    let r = await Tool.run(["resolve", roll] + (dropped.map { ["--export", $0] } ?? []))
    guard r.status == 0, let data = r.out.data(using: .utf8),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
    return Resolved(
        roll: obj["roll"] as? String ?? roll,
        export: obj["export"] as? String,
        fillExport: obj["fill_export"] as? String,
        sheetExport: obj["sheet_export"] as? String,
        bothFormats: obj["both_formats"] as? Bool ?? false,
        scanFolder: obj["scan_folder"] as? String,
        noExport: obj["no_export"] as? Bool ?? false,
        errors: obj["errors"] as? [String] ?? []
    )
}

/// Which export is used, for a roll that has one of each film log app; nil for any other roll.
func exportNote(bothFormats: Bool, used: String?, dropped: Bool) -> String? {
    guard bothFormats, let used else { return nil }
    return "This roll has an afilm and an Exif Notes export. Used here: \(used)"
        + (dropped ? " (the one you dropped)." : ". To use the other one, drop its zip here.")
}

/// Roll shorthand and (for a dropped zip or folder) which path was dropped.
enum Dropped {
    case export(roll: String, path: String)
    case folder(roll: String, path: String)
}

func classifyDrop(_ url: URL) -> Dropped? {
    let name = url.lastPathComponent
    var isDir: ObjCBool = false
    FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir)
    if isDir.boolValue, let n = firstMatch(#"^R(\d+)"#, in: name) { return .folder(roll: "R" + n, path: url.path) }
    if url.pathExtension.lowercased() == "zip", let n = firstMatch(#"^R(\d+)"#, in: name) {
        return .export(roll: "R" + n, path: url.path)
    }
    return nil
}

func loadDroppedURL(_ providers: [NSItemProvider], _ handle: @escaping (URL) -> Void) -> Bool {
    guard let p = providers.first(where: { $0.canLoadObject(ofClass: URL.self) }) else { return false }
    _ = p.loadObject(ofClass: URL.self) { url, _ in
        if let url { DispatchQueue.main.async { handle(url) } }
    }
    return true
}

func chooseRepoFolder() {
    let panel = NSOpenPanel()
    panel.canChooseFiles = false
    panel.canChooseDirectories = true
    panel.message = "Choose the filmstamp folder (the one containing the “filmstamp” tool)"
    if panel.runModal() == .OK, let url = panel.url { Tool.repo = url }
}

// MARK: - View state without @State
//
// With only the Command Line Tools installed, the SwiftUI macro plugin that expands @State is
// missing, so views keep their local state in a tiny ObservableObject instead.

final class Local<T>: ObservableObject {
    @Published var value: T
    init(_ value: T) { self.value = value }
}

// MARK: - Embedded views

struct WebPage: NSViewRepresentable {
    let url: URL
    let token: Int

    func makeCoordinator() -> Coordinator { Coordinator() }
    final class Coordinator { var lastURL: URL?; var lastToken = -1 }

    func makeNSView(context: Context) -> WKWebView { WKWebView(frame: .zero) }
    func updateNSView(_ view: WKWebView, context: Context) {
        guard context.coordinator.lastURL != url || context.coordinator.lastToken != token else { return }
        context.coordinator.lastURL = url
        context.coordinator.lastToken = token
        view.loadFileURL(url, allowingReadAccessTo: url.deletingLastPathComponent())
    }
}

struct PDFPage: NSViewRepresentable {
    let url: URL
    let token: Int

    func makeCoordinator() -> Coordinator { Coordinator() }
    final class Coordinator { var lastToken = -1 }

    func makeNSView(context: Context) -> PDFView {
        let v = PDFView()
        v.autoScales = true
        return v
    }
    func updateNSView(_ view: PDFView, context: Context) {
        guard context.coordinator.lastToken != token else { return }
        context.coordinator.lastToken = token
        view.document = PDFDocument(url: url)
    }
}

struct Banner: View {
    enum Kind { case ok, warn, error, info }
    let kind: Kind
    let text: String
    var body: some View {
        let color: Color = { switch kind { case .ok: return .green; case .warn: return .orange; case .error: return .red; case .info: return .secondary } }()
        Text(text)
            .font(.callout)
            .textSelection(.enabled)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(10)
            .background(color.opacity(0.14))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(color.opacity(0.5)))
            .clipShape(RoundedRectangle(cornerRadius: 8))
    }
}

struct DropZone: View {
    let label: String
    @Binding var targeted: Bool
    var body: some View {
        Text(label)
            .font(.callout)
            .foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, minHeight: 44)
            .overlay(RoundedRectangle(cornerRadius: 8)
                .strokeBorder(style: StrokeStyle(lineWidth: 1.5, dash: [5]))
                .foregroundStyle(targeted ? Color.accentColor : Color.secondary.opacity(0.5)))
    }
}

struct EnvironmentBanner: View {
    @Binding var problems: [String]
    var body: some View {
        if !problems.isEmpty {
            VStack(alignment: .leading, spacing: 6) {
                ForEach(problems, id: \.self) { Banner(kind: .error, text: $0) }
                HStack {
                    Button("Locate filmstamp folder…") { chooseRepoFolder(); problems = Tool.problems() }
                    Button("Check again") { problems = Tool.problems() }
                }
            }
        }
    }
}

// MARK: - Progress

@MainActor
protocol BusyModel: AnyObject { var busy: String? { get set } }

extension BusyModel {
    /// Shows the tool's download notice in place of the current progress text.
    func downloadNotice() -> @MainActor @Sendable (String?) -> Void {
        let label = busy
        return { [weak self] notice in
            if self?.busy != nil { self?.busy = notice ?? label }
        }
    }
}

// MARK: - Stamp

@MainActor
final class StampModel: ObservableObject, BusyModel {
    @Published var roll = ""
    @Published var resolved: Resolved?
    @Published var exportOverride: String?
    @Published var folderOverride: String?
    @Published var busy: String?
    @Published var checkOK = false
    @Published var checkMessage: Banner.Kind = .info
    /// Empty while there is nothing to report; the view then shows the hint.
    @Published var checkText = ""
    @Published var written = false
    @Published var outcome: (kind: Banner.Kind, text: String)?
    @Published var reviewURL: URL?
    @Published var reviewToken = 0
    @Published var log = ""
    /// Frames the film log has no lens for, and the lens picked for each (key). The tool
    /// refuses to write while any of them has no pick, so there is no silent default.
    @Published var lensFrames: [Int] = []
    @Published var lensChoices: [Int: String] = [:]
    @Published var lensOptions: [LensOption] = []
    /// The tool found Lightroom-written XMP in the roll folder and refuses to write it.
    @Published var inLightroom = false
    @Published var bad: [BadValue] = []
    @Published var unknown: UnknownGear?

    private var checkedKey: String?
    private var overrideRoll: String?
    private var task: Task<Void, Never>?

    var exportPath: String? { exportOverride ?? resolved?.export }
    var folderPath: String? { folderOverride ?? resolved?.scanFolder }
    var note: String? {
        exportNote(bothFormats: resolved?.bothFormats ?? false, used: exportPath, dropped: exportOverride != nil)
    }
    var currentKey: String { "\(exportPath ?? "")|\(folderPath ?? "")|\(lensArgs.joined(separator: " "))" }
    /// --lens arguments for the picks made so far, one per lens.
    var lensArgs: [String] {
        let byLens = Dictionary(grouping: lensChoices.keys.sorted(), by: { lensChoices[$0]! })
        return byLens.keys.sorted().flatMap { key in
            ["--lens", byLens[key]!.map(String.init).joined(separator: ",") + "=" + key]
        }
    }
    var lensUnpicked: [Int] { lensFrames.filter { lensChoices[$0] == nil } }

    func pickLens(_ key: String?, frames: [Int]) {
        for f in frames { lensChoices[f] = key }
        guard busy == nil, exportPath != nil, folderPath != nil else { return }
        Task { await check() }   // the review and the write gate must reflect the pick
    }
    var rollID: String { roll.trimmingCharacters(in: .whitespaces).uppercased() }

    /// The write gate. Not a checkbox: it is derived from what was actually checked.
    var canWrite: Bool { busy == nil && checkOK && checkedKey == currentKey && !written && lensUnpicked.isEmpty && !inLightroom }

    func rollEdited() {
        // A drop sets the roll programmatically and has already started its own check.
        if rollID == overrideRoll { return }
        exportOverride = nil; folderOverride = nil; overrideRoll = nil
        reset()
        task?.cancel()
        guard isShorthand(rollID) else { resolved = nil; return }
        task = Task {
            try? await Task.sleep(nanoseconds: 450_000_000)
            if Task.isCancelled { return }
            await refresh()
        }
    }

    func apply(_ dropped: Dropped) {
        guard busy == nil else { return }   // a tool run is in flight; ignore the drop
        switch dropped {
        case .export(let r, let p): roll = r; exportOverride = p; overrideRoll = r
        case .folder(let r, let p): roll = r; folderOverride = p; overrideRoll = r
        }
        reset()
        task?.cancel()
        task = Task { await refresh() }
    }

    private func reset() {
        checkOK = false; checkedKey = nil; written = false; outcome = nil; inLightroom = false
        lensFrames = []; lensChoices = [:]
        bad = []; unknown = nil
        reviewURL = nil      // never show a previous roll's review under a new roll
        checkMessage = .info
        checkText = isShorthand(rollID) ? "Looking for the files…" : ""
    }

    func refresh() async {
        guard isShorthand(rollID), busy == nil else { return }   // one tool run at a time
        busy = "Looking for the files…"
        resolved = await resolveRoll(rollID, dropped: exportOverride)
        busy = nil
        guard let r = resolved else {
            checkMessage = .error; checkText = "Could not run the filmstamp tool."; return
        }
        if exportPath == nil || folderPath == nil {
            checkMessage = .error
            checkText = r.errors.joined(separator: "\n")
            return
        }
        await check()
    }

    private var baseArgs: [String] { [exportPath ?? "", folderPath ?? ""] + lensArgs }

    /// The dry run. There is no "dry run" button: it is the only possible first step.
    func check() async {
        guard exportPath != nil, folderPath != nil, busy == nil else { return }
        let key = currentKey
        busy = "Checking (nothing is written to the scans)…"
        checkOK = false; written = false; outcome = nil; reviewURL = nil
        let r = await Tool.run(baseArgs + ["--no-open"], progress: downloadNotice())
        busy = nil
        guard key == currentKey else { return }   // inputs changed while it ran
        log = r.out + (r.err.isEmpty ? "" : "\n" + r.err)
        bad = badValues(in: r.err)
        unknown = unknownGear(in: r.err + "\n" + r.out)
        if r.status == 0 {
            checkOK = true
            checkedKey = key
            let warnings = firstMatch(#"^(\d+) warning\(s\):"#, in: r.out) ?? "0"
            checkMessage = warnings == "0" ? .ok : .warn
            let blank = matches(#"Frame (\d+): no lens recorded"#, in: r.out).compactMap(Int.init)
            if !blank.isEmpty {
                lensFrames = Array(Set(lensFrames).union(blank)).sorted()
                if lensOptions.isEmpty { lensOptions = await loadLenses() }
            }
            inLightroom = r.out.contains("This roll is in Lightroom")
            checkText = inLightroom
                ? "This roll is in Lightroom. Make corrections there. Nothing can be written from here."
                : lensUnpicked.isEmpty
                ? "Check passed — \(warnings) warning(s). Compare each scan with its phone snap, then Write."
                : "No lens is recorded for frame(s) \(lensUnpicked.map(String.init).joined(separator: ", ")). Pick the lens below, then Write."
            if !lensUnpicked.isEmpty || inLightroom { checkMessage = .warn }
            showReview(from: r.out)
        } else {
            checkMessage = .error
            checkText = r.err.trimmingCharacters(in: .whitespacesAndNewlines)
            if checkText.isEmpty { checkText = "The check failed (exit \(r.status))." }
        }
    }

    func saveFixes() async {
        guard busy == nil, let export = exportPath else { return }
        if let problem = await correctExport(export, bad) {
            checkMessage = .error; checkText = problem
            return
        }
        await check()
    }

    private func showReview(from out: String) {
        if let path = firstMatch(#"^Wrote (.+\.html)$"#, in: out) {
            reviewURL = URL(fileURLWithPath: path)
        } else if out.contains("No review page produced"), let folder = folderPath {
            // the roll already has a record of a real write; show that one
            let name = "\(rollID).html"
            reviewURL = URL(fileURLWithPath: folder).appendingPathComponent(name)
            checkText += " This roll already has a record of an earlier write, shown here unchanged."
            if out.contains("is OUT OF DATE") {
                checkMessage = .warn
                checkText += " That record is OUT OF DATE: a fresh check gives different values (e.g. the lens). Re-stamp the roll to update the files and the record."
            }
        }
        reviewToken += 1
    }

    func write(force: Bool) async {
        guard busy == nil, !inLightroom, canWrite || (force && checkOK) else { return }
        busy = "Writing and verifying every file…"
        var args = baseArgs + ["--write", "--no-open"]
        if force { args.append("--force") }
        let r = await Tool.run(args, progress: downloadNotice())
        busy = nil
        log = r.out + (r.err.isEmpty ? "" : "\n" + r.err)
        written = true
        if r.status == 3 {
            // Exit 3: every file was written and verified; only the export archive copy failed.
            outcome = (.warn, "Written and verified — but the export could not be archived. Do not re-stamp; the files are correct.\n" + r.err.trimmingCharacters(in: .whitespacesAndNewlines))
        } else if r.status == 0, let skipped = firstMatch(#"^Wrote and verified 0 file\(s\); ([1-9]\d*) already stamped"#, in: r.out) {
            outcome = (.warn, "Nothing was written: all \(skipped) file(s) are already stamped. To replace what is in them, use “Re-stamp files that are already stamped…” below.")
        } else if r.status == 0 {
            let lines = r.out.split(separator: "\n").map(String.init)
                .filter { $0.hasPrefix("Wrote and verified") || $0.hasPrefix("Archived") || $0.hasPrefix("Already archived") }
            outcome = (.ok, "Written and verified.\n" + lines.joined(separator: "\n"))
        } else {
            outcome = (.error, "NOT everything was written and verified. Nothing is left unchecked:\n" + r.err)
        }
        showReview(from: r.out)
    }
}

struct StampView: View {
    @StateObject private var m = StampModel()
    @ObservedObject private var filmLog = FilmLog.shared
    @StateObject private var targeted = Local(false)
    @StateObject private var problems = Local(Tool.problems())
    @StateObject private var showForce = Local(false)
    @StateObject private var forceConfirm = Local("")

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            EnvironmentBanner(problems: $problems.value)
            HStack {
                Text("Roll").font(.headline)
                TextField("R49", text: $m.roll)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 120)
                    .onChange(of: m.roll) { m.rollEdited() }
                    .disabled(m.busy != nil)
                DropZone(label: "or drop the \(filmLog.name) zip / the roll folder here", targeted: $targeted.value)
                    .onDrop(of: [.fileURL], isTargeted: $targeted.value) { providers in
                        guard m.busy == nil else { return false }
                        return loadDroppedURL(providers) { url in if let d = classifyDrop(url) { m.apply(d) } }
                    }
            }
            VStack(alignment: .leading, spacing: 2) {
                pathLine("roll export", m.exportPath)
                pathLine("scan folder", m.folderPath)
            }
            if let note = m.note { Banner(kind: .info, text: note) }
            if let busy = m.busy { ProgressView(busy).controlSize(.small) }
            Banner(kind: m.checkMessage, text: m.checkText.isEmpty ? filmLog.rollHint : m.checkText)
            if !m.lensFrames.isEmpty { lensPicker }
            if let gear = m.unknown { GearForm(gear: gear) { Task { await m.check() } }.id(gear.name) }
            if !m.bad.isEmpty { BadValuesForm(values: $m.bad) { Task { await m.saveFixes() } } }

            if let url = m.reviewURL {
                WebPage(url: url, token: m.reviewToken)
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.3)))
            } else {
                Spacer()
            }

            if let o = m.outcome { Banner(kind: o.kind, text: o.text) }

            HStack {
                Button(action: { Task { await m.write(force: false) } }) {
                    Label("Write", systemImage: "square.and.pencil").frame(minWidth: 90)
                }
                .buttonStyle(.borderedProminent)
                .disabled(!m.canWrite || !problems.value.isEmpty)
                .help("Enabled only after a check has passed for exactly these inputs")
                Button("Check again") { Task { await m.check() } }
                    .disabled(m.busy != nil || m.exportPath == nil || m.folderPath == nil)
                Spacer()
                DisclosureGroup("Re-stamp files that are already stamped…", isExpanded: $showForce.value) {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("This replaces metadata that is already in the files, including values edited since. Type the roll number to confirm.")
                            .font(.caption).foregroundStyle(.secondary)
                        HStack {
                            TextField("type \(m.rollID)", text: $forceConfirm.value).textFieldStyle(.roundedBorder).frame(width: 110)
                            Button("Re-stamp (--force)", role: .destructive) {
                                forceConfirm.value = ""; showForce.value = false
                                Task { await m.write(force: true) }
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.red)   // grey would look the same whether or not it can be pressed
                            .disabled(forceConfirm.value.uppercased() != m.rollID || !(m.checkOK) || m.inLightroom || m.busy != nil)
                        }
                    }
                }
                .frame(width: 330)
            }
            DisclosureGroup("Tool output") {
                ScrollView { Text(m.log).font(.system(.caption, design: .monospaced)).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading) }
                    .frame(height: 110)
            }
        }
        .padding(14)
    }

    /// Shown only when the film log has no lens for some frames.
    private var lensPicker: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("Lens for frame(s) \(m.lensFrames.map(String.init).joined(separator: ", "))").font(.headline)
                Picker("", selection: Binding<String?>(
                    get: {
                        let keys = Set(m.lensFrames.map { m.lensChoices[$0] })
                        return keys.count == 1 ? keys.first! : nil
                    },
                    set: { m.pickLens($0, frames: m.lensFrames) }
                )) {
                    Text("Choose a lens…").tag(String?.none)
                    ForEach(m.lensOptions, id: \.key) { Text($0.model).tag(String?.some($0.key)) }
                }
                .labelsHidden().frame(width: 280).disabled(m.busy != nil)
            }
            if m.lensFrames.count > 1 {
                DisclosureGroup("Different lens for some frames") {
                    ForEach(m.lensFrames, id: \.self) { f in
                        HStack {
                            Text("Frame \(f)").frame(width: 70, alignment: .leading)
                            Picker("", selection: Binding<String?>(
                                get: { m.lensChoices[f] },
                                set: { m.pickLens($0, frames: [f]) }
                            )) {
                                Text("Choose a lens…").tag(String?.none)
                                ForEach(m.lensOptions, id: \.key) { Text($0.model).tag(String?.some($0.key)) }
                            }
                            .labelsHidden().frame(width: 280).disabled(m.busy != nil)
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder private func pathLine(_ label: String, _ path: String?) -> some View {
        HStack(spacing: 6) {
            Image(systemName: path == nil ? "xmark.circle" : "checkmark.circle")
                .foregroundStyle(path == nil ? Color.secondary : Color.green)
            Text(label).foregroundStyle(.secondary).frame(width: 90, alignment: .leading)
            Text(path ?? "—").font(.system(.callout, design: .monospaced)).lineLimit(1).truncationMode(.middle)
        }
    }
}

// MARK: - Positives

/// Colour rolls only. SmartConvert saves its TIFFs into a subfolder, which Stamp and the
/// contact sheet never look at; `filmstamp positives` moves each one up, named after its
/// master scan with -positive.tif. The dry run runs by itself, and Move is enabled only after
/// it passed for exactly this folder and this Replace setting.
@MainActor
final class PositivesModel: ObservableObject, BusyModel {
    nonisolated static let hint = "Colour rolls, after SmartConvert: type a roll number like R56, or drop the roll folder. Black-and-white rolls go straight to Stamp."

    @Published var roll = ""
    @Published var folder: String?
    @Published var replace = false
    @Published var busy: String?
    @Published var message: (kind: Banner.Kind, text: String) = (.info, PositivesModel.hint)
    @Published var log = ""
    /// Files the passed dry run would move.
    @Published var pending = 0
    @Published var moved = false

    private var checkedKey: String?
    private var overrideRoll: String?
    private var task: Task<Void, Never>?

    var rollID: String { roll.trimmingCharacters(in: .whitespaces).uppercased() }
    var currentKey: String { "\(folder ?? "")|\(replace)" }
    var canMove: Bool { busy == nil && folder != nil && checkedKey == currentKey && pending > 0 && !moved }

    func rollEdited() {
        // A dropped folder sets the roll programmatically and has already started its check.
        if rollID == overrideRoll { return }
        overrideRoll = nil
        folder = nil
        reset()
        task?.cancel()
        guard isShorthand(rollID) else { return }
        task = Task {
            try? await Task.sleep(nanoseconds: 450_000_000)
            if Task.isCancelled { return }
            let asked = rollID
            let r = await resolveRoll(asked)
            if Task.isCancelled || asked != rollID { return }   // superseded by a newer roll
            folder = r?.scanFolder
            guard folder != nil else {
                message = (.error, r?.errors.last ?? "Roll folder not found.")
                return
            }
            await check()
        }
    }

    func apply(_ d: Dropped) {
        guard busy == nil else { return }   // a tool run is in flight; ignore the drop
        task?.cancel()
        switch d {
        case .folder(let r, let p):
            roll = r; overrideRoll = r; folder = p
            reset()
            task = Task { await check() }
        case .export(let r, _):
            roll = r
            rollEdited()
        }
    }

    private func reset() {
        checkedKey = nil; pending = 0; moved = false; log = ""
        message = (.info, isShorthand(rollID) ? "Looking for the roll folder…" : Self.hint)
    }

    private var args: [String] { ["positives", folder ?? ""] + (replace ? ["--force"] : []) }

    /// The dry run: lists what would move, moves nothing.
    func check() async {
        guard folder != nil, busy == nil else { return }
        let key = currentKey
        busy = "Checking (nothing is moved)…"
        checkedKey = nil; pending = 0; moved = false
        let r = await Tool.run(args, progress: downloadNotice())
        busy = nil
        guard key == currentKey else { return }   // inputs changed while it ran
        log = r.out + (r.err.isEmpty ? "" : "\n" + r.err)
        guard r.status == 0 else {
            let err = r.err.trimmingCharacters(in: .whitespacesAndNewlines)
            message = (.error, err.isEmpty ? "The check failed (exit \(r.status))." : err)
            return
        }
        checkedKey = key
        pending = Int(firstMatch(#"Add --write to move (\d+) file"#, in: r.out) ?? "") ?? 0
        let skipped = r.out.contains("\nSkipped ") || r.out.hasPrefix("Skipped ")
        if pending > 0 {
            message = (.ok, "\(pending) file(s) ready to move into the roll folder. Check the list, then Move.")
        } else {
            let last = r.out.split(separator: "\n").last.map(String.init) ?? "Nothing to move."
            message = (.info, last + (skipped && !replace
                ? " To put newer files from the subfolder in their place, tick Replace." : ""))
        }
    }

    func move() async {
        guard canMove else { return }
        busy = "Moving…"
        let r = await Tool.run(args + ["--write"], progress: downloadNotice())
        busy = nil
        log = r.out + (r.err.isEmpty ? "" : "\n" + r.err)
        moved = true
        if r.status == 0, let done = firstMatch(#"^(Moved \d+ file\(s\) into .+)$"#, in: r.out) {
            message = (.ok, done + " Next: Stamp.")
        } else {
            let err = r.err.trimmingCharacters(in: .whitespacesAndNewlines)
            message = (.error, err.isEmpty ? "The move failed (exit \(r.status))." : err)
        }
    }
}

struct PositivesView: View {
    @StateObject private var m = PositivesModel()
    @StateObject private var targeted = Local(false)
    @StateObject private var problems = Local(Tool.problems())

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            EnvironmentBanner(problems: $problems.value)
            HStack {
                Text("Roll").font(.headline)
                TextField("R56", text: $m.roll)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 120)
                    .onChange(of: m.roll) { m.rollEdited() }
                    .disabled(m.busy != nil)
                DropZone(label: "or drop the roll folder here", targeted: $targeted.value)
                    .onDrop(of: [.fileURL], isTargeted: $targeted.value) { providers in
                        guard m.busy == nil else { return false }
                        return loadDroppedURL(providers) { url in if let d = classifyDrop(url) { m.apply(d) } }
                    }
            }
            HStack(spacing: 6) {
                Image(systemName: m.folder == nil ? "xmark.circle" : "checkmark.circle")
                    .foregroundStyle(m.folder == nil ? Color.secondary : Color.green)
                Text("roll folder").foregroundStyle(.secondary).frame(width: 90, alignment: .leading)
                Text(m.folder ?? "—").font(.system(.callout, design: .monospaced)).lineLimit(1).truncationMode(.middle)
            }
            if let busy = m.busy { ProgressView(busy).controlSize(.small) }
            Banner(kind: m.message.kind, text: m.message.text)
            ScrollView {
                Text(m.log)
                    .font(.system(.callout, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(8)
            }
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.3)))
            HStack {
                Button(action: { Task { await m.move() } }) {
                    Label("Move", systemImage: "arrow.up.doc").frame(minWidth: 90)
                }
                .buttonStyle(.borderedProminent)
                .disabled(!m.canMove || !problems.value.isEmpty)
                .help("Enabled only after a check has passed for exactly this folder")
                Button("Check again") { Task { await m.check() } }
                    .disabled(m.busy != nil || m.folder == nil)
                Toggle("Replace existing -positive.tif (the old one is kept in the subfolder)", isOn: $m.replace)
                    .onChange(of: m.replace) { Task { await m.check() } }
                    .disabled(m.busy != nil || m.folder == nil)
                Spacer()
                if let f = m.folder {
                    Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: f)]) }
                }
            }
        }
        .padding(14)
    }
}

// MARK: - Contact sheet

@MainActor
final class SheetModel: ObservableObject, BusyModel {
    @Published var roll = ""
    @Published var subtitle = ""
    @Published var folder: String?
    @Published var busy: String?
    @Published var message: (kind: Banner.Kind, text: String) = (.info, "Type a roll number like R49, or drop the roll folder.")
    @Published var pdfURL: URL?
    @Published var token = 0
    @Published var canReplace = false

    private var task: Task<Void, Never>?
    var rollID: String { roll.trimmingCharacters(in: .whitespaces).uppercased() }

    func rollEdited() {
        folder = nil; pdfURL = nil; canReplace = false
        task?.cancel()
        guard isShorthand(rollID) else { message = (.info, "Type a roll number like R49, or drop the roll folder."); return }
        task = Task {
            try? await Task.sleep(nanoseconds: 450_000_000)
            if Task.isCancelled { return }
            let asked = rollID
            let r = await resolveRoll(asked)
            if Task.isCancelled || asked != rollID { return }   // superseded by a newer roll
            folder = r?.scanFolder
            message = folder == nil ? (.error, (r?.errors.last ?? "Roll folder not found.")) : (.info, "Ready." + Self.exportText(r))
        }
    }

    private static func exportText(_ r: Resolved?) -> String {
        guard let r, r.bothFormats, let used = r.sheetExport else { return "" }
        return " This roll has an afilm and an Exif Notes export. If the scans lack the camera, film or year, it is read from \(used)."
    }

    func make(replace: Bool) async {
        guard folder != nil else { return }
        busy = "Making the contact sheet…"
        var args = ["sheet", rollID, "--no-open"]
        if !subtitle.trimmingCharacters(in: .whitespaces).isEmpty { args += ["--subtitle", subtitle] }
        if replace { args.append("--force") }
        let r = await Tool.run(args, progress: downloadNotice())
        busy = nil
        canReplace = false
        if r.status == 0, let path = firstMatch(#"^Wrote (.+\.pdf)$"#, in: r.out) {
            pdfURL = URL(fileURLWithPath: path); token += 1
            let warnings = r.err.split(separator: "\n").filter { $0.hasPrefix("WARNING") }.joined(separator: "\n")
            let notes = r.out.split(separator: "\n").filter { $0.hasPrefix("NOTE") || $0.hasPrefix("Gap") || $0.hasPrefix("Filled") }.joined(separator: "\n")
            let extra = [warnings, notes].filter { !$0.isEmpty }.joined(separator: "\n")
            message = (warnings.isEmpty ? .ok : .warn, "Wrote \(path)" + (extra.isEmpty ? "" : "\n" + extra))
        } else {
            let err = r.err.trimmingCharacters(in: .whitespacesAndNewlines)
            canReplace = err.contains("already exists")
            message = (.error, err.isEmpty ? "The tool failed (exit \(r.status))." : err)
        }
    }

    func apply(_ d: Dropped) {
        switch d { case .export(let r, _), .folder(let r, _): roll = r }
        rollEdited()
    }
}

struct SheetView: View {
    @StateObject private var m = SheetModel()
    @StateObject private var targeted = Local(false)
    @StateObject private var problems = Local(Tool.problems())
    @StateObject private var confirmReplace = Local(false)

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            EnvironmentBanner(problems: $problems.value)
            HStack {
                Text("Roll").font(.headline)
                TextField("R49", text: $m.roll).textFieldStyle(.roundedBorder).frame(width: 120)
                    .onChange(of: m.roll) { m.rollEdited() }
                Text("Subtitle").font(.headline)
                TextField("optional, e.g. Point Pelee & Niagara", text: $m.subtitle).textFieldStyle(.roundedBorder)
            }
            DropZone(label: "or drop the roll folder here", targeted: $targeted.value)
                .onDrop(of: [.fileURL], isTargeted: $targeted.value) { providers in
                    loadDroppedURL(providers) { url in if let d = classifyDrop(url) { m.apply(d) } }
                }
            if let busy = m.busy { ProgressView(busy).controlSize(.small) }
            Banner(kind: m.message.kind, text: m.message.text)
            if let url = m.pdfURL {
                PDFPage(url: url, token: m.token)
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.3)))
            } else { Spacer() }
            HStack {
                Button("Make contact sheet") { Task { await m.make(replace: false) } }
                    .buttonStyle(.borderedProminent)
                    .disabled(m.folder == nil || m.busy != nil || !problems.value.isEmpty)
                if m.canReplace {
                    Button("Replace the existing sheet…", role: .destructive) { confirmReplace.value = true }
                }
                Spacer()
                if let url = m.pdfURL {
                    Button("Open in Preview") { NSWorkspace.shared.open(url) }
                    Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([url]) }
                }
            }
        }
        .padding(14)
        .confirmationDialog("Replace the existing \(m.rollID).pdf?", isPresented: $confirmReplace.value) {
            Button("Replace", role: .destructive) { Task { await m.make(replace: true) } }
        } message: { Text("The old sheet is overwritten.") }
    }
}

// MARK: - Fill

/// Old rolls that are already in Lightroom: `filmstamp fill` adds the tags their files lack and
/// never overwrites. The dry run runs by itself, and Write is enabled only after it passed for
/// exactly this roll and folder. There is no --force.
@MainActor
final class FillModel: ObservableObject, BusyModel {
    nonisolated static let hint = "Rolls already in Lightroom: type a roll number like R1, or drop the export zip or the roll folder. New rolls go to Stamp."

    @Published var roll = ""
    @Published var folder: String?
    @Published var busy: String?
    @Published var message: (kind: Banner.Kind, text: String) = (.info, FillModel.hint)
    @Published var log = ""
    /// Files the passed dry run would add tags to.
    @Published var pending = 0
    @Published var written = false
    /// Work on the "-final" files only and replace their camera data with the Exif Notes values.
    @Published var finalsOnly = false
    /// The roll has no export, so camera and film are chosen by hand.
    @Published var manual = false
    @Published var bad: [BadValue] = []
    @Published var unknown: UnknownGear?
    /// The export fill reads: the dropped one, else the one the tool finds.
    @Published var export: String?
    @Published var exportDropped = false
    @Published private var bothFormats = false
    var note: String? { manual ? nil : exportNote(bothFormats: bothFormats, used: export, dropped: exportDropped) }
    @Published var camera = ""
    @Published var film = ""
    @Published var lens = ""
    @Published var cameras: [CameraOption] = []
    @Published var films: [FilmOption] = []
    @Published var lenses: [LensOption] = []

    private var checkedKey: String?
    private var overrideRoll: String?
    private var task: Task<Void, Never>?

    var rollID: String { roll.trimmingCharacters(in: .whitespaces).uppercased() }
    var currentKey: String { "\(finalsOnly)|\(rollID)|\(export ?? "")|\(folder ?? "")|\(manual ? "\(camera)|\(film)|\(lens)" : "")" }
    var fixedLens: Bool { cameras.first { $0.key == camera }?.fixedLens ?? false }
    var canWrite: Bool { busy == nil && folder != nil && checkedKey == currentKey && pending > 0 && !written }

    func rollEdited() {
        // A dropped folder sets the roll programmatically and has already started its check.
        if rollID == overrideRoll { return }
        overrideRoll = nil
        folder = nil
        reset()
        task?.cancel()
        guard isShorthand(rollID) else { return }
        task = Task {
            try? await Task.sleep(nanoseconds: 450_000_000)
            if Task.isCancelled { return }
            await find()
        }
    }

    func apply(_ d: Dropped) {
        guard busy == nil else { return }   // a tool run is in flight; ignore the drop
        task?.cancel()
        // A zip and a folder dropped one after the other for the same roll belong together.
        let sameRoll: Bool
        switch d { case .folder(let r, _), .export(let r, _): sameRoll = r == overrideRoll }
        var droppedExport = sameRoll && exportDropped ? export : nil
        var droppedFolder = sameRoll ? folder : nil
        switch d {
        case .folder(let r, let p): roll = r; overrideRoll = r; droppedFolder = p
        case .export(let r, let p): roll = r; overrideRoll = r; droppedExport = p
        }
        folder = droppedFolder
        reset()
        export = droppedExport; exportDropped = droppedExport != nil
        task = Task { await find() }
    }

    /// Looks up what was not dropped, then starts the dry run.
    private func find() async {
        let asked = rollID
        let r = await resolveRoll(asked, dropped: exportDropped ? export : nil)
        if Task.isCancelled || asked != rollID { return }   // superseded by a newer roll
        folder = folder ?? r?.scanFolder
        guard folder != nil else {
            message = (.error, r?.errors.last ?? "Roll folder not found.")
            return
        }
        if !exportDropped { export = r?.fillExport }
        bothFormats = r?.bothFormats ?? false
        await start(noExport: !exportDropped && (r?.noExport ?? false))
    }

    private func reset() {
        checkedKey = nil; pending = 0; written = false; log = ""
        manual = false; camera = ""; film = ""; lens = ""
        bad = []; unknown = nil
        export = nil; exportDropped = false; bothFormats = false
        message = (.info, isShorthand(rollID) ? "Looking for the roll folder…" : Self.hint)
    }

    private var args: [String] {
        var a = ["fill", manual ? rollID : export ?? rollID, folder ?? ""]
        if finalsOnly { a.append("--finals") }
        if manual {
            a += ["--camera", camera, "--film", film]
            if !lens.isEmpty && !fixedLens { a += ["--lens", lens] }
        }
        return a
    }

    private func start(noExport: Bool) async {
        guard noExport else { await check(); return }
        if finalsOnly {
            message = (.error, "No Exif Notes export for \(rollID). Final files take Exif Notes values only.")
            return
        }
        let gear = await loadGear()
        let found = await loadLenses()
        if Task.isCancelled { return }
        cameras = gear.cameras; films = gear.films; lenses = found
        manual = true
        message = (.info, "No \(FilmLog.shared.name) export for \(rollID). Choose camera and film stock to fill what is known.")
    }

    /// A choice changed: the passed dry run no longer applies.
    func gearChanged() {
        guard manual else { return }
        checkedKey = nil; pending = 0; written = false; log = ""
        if !camera.isEmpty && !film.isEmpty { task = Task { await check() } }
    }

    /// The mode changed: the passed dry run no longer applies.
    func modeChanged() {
        checkedKey = nil; pending = 0; written = false; log = ""
        if folder != nil { task = Task { await check() } }
    }

    /// The dry run: lists what would be added or replaced, writes nothing.
    func check() async {
        guard folder != nil, busy == nil else { return }
        if manual && (camera.isEmpty || film.isEmpty) { return }
        let key = currentKey
        busy = "Checking (nothing is written)…"
        checkedKey = nil; pending = 0; written = false
        let r = await Tool.run(args, progress: downloadNotice())
        busy = nil
        guard key == currentKey else { return }   // inputs changed while it ran
        log = r.out + (r.err.isEmpty ? "" : "\n" + r.err)
        bad = badValues(in: r.err)
        unknown = unknownGear(in: r.err + "\n" + r.out)
        guard r.status == 0 else {
            let err = r.err.trimmingCharacters(in: .whitespacesAndNewlines)
            message = (.error, err.isEmpty ? "The check failed (exit \(r.status))." : err)
            return
        }
        checkedKey = key
        if finalsOnly {
            pending = Int(firstMatch(#"^(\d+) of \d+ final file\(s\) would change"#, in: r.out) ?? "") ?? 0
            message = pending > 0
                ? (.ok, "\(pending) final file(s) would change. Check the old and new values, then Write.")
                : (.info, "The final files already match the log.")
            return
        }
        pending = Int(firstMatch(#"^(\d+) of \d+ file\(s\) would get additions"#, in: r.out) ?? "") ?? 0
        let differing = matches(#"^\s+note: (date differs):"#, in: r.out).count
        let dates = differing > 0 ? " \(differing) file(s) have a date that differs from the log, see below." : ""
        message = pending > 0
            ? (.ok, "\(pending) file(s) would get additions. Check the list, then Write." + dates)
            : (.info, "Nothing missing in these files." + dates)
    }

    func saveFixes() async {
        guard busy == nil, let export else { return }
        if let problem = await correctExport(export, bad) {
            message = (.error, problem)
            return
        }
        await check()
    }

    func write() async {
        guard canWrite else { return }
        busy = "Writing and verifying…"
        let r = await Tool.run(args + ["--write"], progress: downloadNotice())
        busy = nil
        log = r.out + (r.err.isEmpty ? "" : "\n" + r.err)
        written = true
        if r.status == 0, let done = firstMatch(#"^((?:Added|Replaced) and verified in .+)$"#, in: r.out) {
            message = (.ok, done)
        } else {
            let err = r.err.trimmingCharacters(in: .whitespacesAndNewlines)
            message = (.error, err.isEmpty ? "The fill failed (exit \(r.status))." : err)
        }
    }
}

struct FillView: View {
    @StateObject private var m = FillModel()
    @ObservedObject private var filmLog = FilmLog.shared
    @StateObject private var targeted = Local(false)
    @StateObject private var problems = Local(Tool.problems())

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            EnvironmentBanner(problems: $problems.value)
            HStack {
                Text("Roll").font(.headline)
                TextField("R1", text: $m.roll)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 120)
                    .onChange(of: m.roll) { m.rollEdited() }
                    .disabled(m.busy != nil)
                DropZone(label: "or drop the \(filmLog.name) zip / the roll folder here", targeted: $targeted.value)
                    .onDrop(of: [.fileURL], isTargeted: $targeted.value) { providers in
                        guard m.busy == nil else { return false }
                        return loadDroppedURL(providers) { url in if let d = classifyDrop(url) { m.apply(d) } }
                    }
            }
            HStack(spacing: 6) {
                Image(systemName: m.folder == nil ? "xmark.circle" : "checkmark.circle")
                    .foregroundStyle(m.folder == nil ? Color.secondary : Color.green)
                Text("roll folder").foregroundStyle(.secondary).frame(width: 90, alignment: .leading)
                Text(m.folder ?? "—").font(.system(.callout, design: .monospaced)).lineLimit(1).truncationMode(.middle)
            }
            if let export = m.export {
                HStack(spacing: 6) {
                    Image(systemName: "checkmark.circle").foregroundStyle(Color.green)
                    Text("roll export").foregroundStyle(.secondary).frame(width: 90, alignment: .leading)
                    Text(export).font(.system(.callout, design: .monospaced)).lineLimit(1).truncationMode(.middle)
                }
            }
            if let note = m.note { Banner(kind: .info, text: note) }
            if m.manual {
                HStack(spacing: 14) {
                    Picker("Camera", selection: $m.camera) {
                        Text("Choose…").tag("")
                        ForEach(m.cameras, id: \.key) { Text($0.label).tag($0.key) }
                    }
                    Picker("Film", selection: $m.film) {
                        Text("Choose…").tag("")
                        ForEach(m.films, id: \.key) { Text($0.label).tag($0.key) }
                    }
                    if !m.fixedLens {
                        Picker("Lens", selection: $m.lens) {
                            Text("Not known").tag("")
                            ForEach(m.lenses, id: \.key) { Text($0.model).tag($0.key) }
                        }
                    }
                }
                .disabled(m.busy != nil)
                .onChange(of: m.camera) { m.gearChanged() }
                .onChange(of: m.film) { m.gearChanged() }
                .onChange(of: m.lens) { m.gearChanged() }
            }
            Toggle("Final files only, use Exif Notes values", isOn: $m.finalsOnly)
                .disabled(m.busy != nil || m.manual)
                .onChange(of: m.finalsOnly) { m.modeChanged() }
            if let busy = m.busy { ProgressView(busy).controlSize(.small) }
            Banner(kind: m.message.kind, text: m.message.text)
            if let gear = m.unknown { GearForm(gear: gear) { Task { await m.check() } }.id(gear.name) }
            if !m.bad.isEmpty { BadValuesForm(values: $m.bad) { Task { await m.saveFixes() } } }
            ScrollView {
                Text(m.log)
                    .font(.system(.callout, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(8)
            }
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.3)))
            HStack {
                Button(action: { Task { await m.write() } }) {
                    Label("Write", systemImage: "square.and.pencil").frame(minWidth: 90)
                }
                .buttonStyle(.borderedProminent)
                .disabled(!m.canWrite || !problems.value.isEmpty)
                .help("Enabled only after a check has passed for exactly this roll")
                Button("Check again") { Task { await m.check() } }
                    .disabled(m.busy != nil || m.folder == nil)
                Spacer()
                if let f = m.folder {
                    Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: f)]) }
                }
            }
        }
        .padding(14)
    }
}

// MARK: - Settings

@MainActor
final class SettingsModel: ObservableObject {
    @Published var text = ""
    @Published var original = ""
    @Published var message: (kind: Banner.Kind, text: String)?
    @Published var busy = false

    var dirty: Bool { text != original }

    func load() {
        // No settings yet: start from the example; Save creates the file.
        if !FileManager.default.fileExists(atPath: Tool.profile.path),
           let example = try? String(contentsOf: Tool.exampleProfile, encoding: .utf8) {
            original = ""; text = example
            message = (.info, "No settings yet. Edit this example, then Save to create \(Tool.profile.path).")
            return
        }
        do {
            original = try String(contentsOf: Tool.profile, encoding: .utf8)
            text = original
            message = nil
        } catch {
            message = (.error, "Could not read \(Tool.profile.path): \(error.localizedDescription)")
        }
    }

    /// Validated by the tool itself, on a temp copy, so a broken profile is never saved.
    func validate(_ candidate: String? = nil) async -> Bool {
        let candidate = candidate ?? text
        busy = true; defer { busy = false }
        let tmp = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("filmstamp-profile-check-\(UUID().uuidString).toml")
        do { try candidate.write(to: tmp, atomically: true, encoding: .utf8) }
        catch { message = (.error, "Could not write a temp file: \(error.localizedDescription)"); return false }
        let r = await Tool.run(["check-profile", tmp.path])
        try? FileManager.default.removeItem(at: tmp)
        if r.status == 0 { message = (.ok, r.out.trimmingCharacters(in: .whitespacesAndNewlines)); return true }
        message = (.error, r.err.trimmingCharacters(in: .whitespacesAndNewlines)); return false
    }

    func save() async {
        // Validate and save the very same text, whatever is typed while the tool runs.
        let snapshot = text
        guard await validate(snapshot) else { return }
        let backup = Tool.profile.appendingPathExtension("bak")
        do {
            let files = FileManager.default
            try files.createDirectory(at: Tool.profile.deletingLastPathComponent(), withIntermediateDirectories: true)
            let existed = files.fileExists(atPath: Tool.profile.path)
            if existed {
                try? files.removeItem(at: backup)
                try files.copyItem(at: Tool.profile, to: backup)
            }
            try snapshot.write(to: Tool.profile, atomically: true, encoding: .utf8)
            original = snapshot
            await FilmLog.shared.load()
            message = (.ok, existed ? "Saved. The previous version is kept as roll-profile.toml.bak." : "Saved.")
        } catch {
            message = (.error, "Could not save: \(error.localizedDescription)")
        }
    }
}

struct ProfileFileView: View {
    @StateObject private var m = SettingsModel()
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("roll-profile.toml").font(.headline)
            Text("The one source of truth for cameras, lenses, serials, film stocks, filters and paths — the command line reads the same file. Save is refused unless the tool accepts it.")
                .font(.caption).foregroundStyle(.secondary)
            TextEditor(text: $m.text)
                .font(.system(.body, design: .monospaced))
                .disabled(m.busy)
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.3)))
            if let msg = m.message { Banner(kind: msg.kind, text: msg.text) }
            HStack {
                Button("Validate") { Task { _ = await m.validate() } }.disabled(m.busy)
                Button("Save") { Task { await m.save() } }.buttonStyle(.borderedProminent).disabled(m.busy || !m.dirty)
                Button("Revert") { m.load() }.disabled(!m.dirty)
                Spacer()
                Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([Tool.profile]) }
            }
        }
        .onAppear { if !m.dirty { m.load() } }   // never discard unsaved edits on a tab switch
    }
}

// MARK: - Settings forms

let filmFormats = ["35mm", "6x4.5", "6x6", "6x7", "6x9"]

struct FieldSpec {
    enum Kind { case text, number, toggle, folder, format, filmType, lens, filmLog }
    let name: String
    let label: String
    var kind: Kind = .text
    var hint = ""
}

enum SettingsSection: String, CaseIterable {
    case general, camera, lens, film, filter, advanced

    var title: String {
        switch self {
        case .general: return "General"
        case .camera: return "Cameras"
        case .lens: return "Lenses"
        case .film: return "Film stocks"
        case .filter: return "Filters"
        case .advanced: return "Advanced"
        }
    }

    @MainActor var fields: [FieldSpec] {
        switch self {
        case .general: return [
            FieldSpec(name: "safety_root", label: "Scans folder", kind: .folder),
            FieldSpec(name: "film_log", label: "Film log", kind: .filmLog),
            FieldSpec(name: "downloads_dir", label: "\(FilmLog.shared.name) exports", kind: .folder),
            FieldSpec(name: "artist", label: "Your name"),
            FieldSpec(name: "copyright", label: "Copyright"),
            FieldSpec(name: "timezone", label: "Time zone", hint: "Europe/Berlin")]
        case .camera: return [
            FieldSpec(name: "make", label: "Make"),
            FieldSpec(name: "model", label: "Model"),
            FieldSpec(name: "film_format", label: "Film format", kind: .format),
            FieldSpec(name: "body_serial", label: "Body serial", hint: "optional"),
            FieldSpec(name: "default_lens", label: "Usual lens", kind: .lens),
            FieldSpec(name: "fixed_lens", label: "Lens cannot be changed", kind: .toggle),
            FieldSpec(name: "expected_frames", label: "Frames per roll", kind: .number, hint: "optional"),
            FieldSpec(name: "keyword", label: "Keyword", hint: "if not the model"),
            FieldSpec(name: "film_holder", label: "Film holder", hint: "optional")]
        case .lens: return [
            FieldSpec(name: "model", label: "Model"),
            FieldSpec(name: "make", label: "Maker", hint: "optional"),
            FieldSpec(name: "focal_length_mm", label: "Focal length (mm)", kind: .number, hint: "optional"),
            FieldSpec(name: "lens_serial", label: "Serial", hint: "optional"),
            FieldSpec(name: "alias_of", label: "Other spelling of", kind: .lens)]
        case .film: return [
            FieldSpec(name: "name", label: "Keyword", hint: "Ilford HP5 Plus"),
            FieldSpec(name: "type", label: "Type", kind: .filmType)]
        case .filter: return [FieldSpec(name: "name", label: "Keyword", hint: "orange filter")]
        case .advanced: return []
        }
    }

    /// What the entry's name is for, shown when adding one.
    @MainActor var keyHint: String {
        switch self {
        case .camera: return "Name in the \(FilmLog.shared.name) log"
        case .lens: return "Name in the \(FilmLog.shared.name) log"
        case .film: return "Text in the roll name"
        default: return "Short name"
        }
    }
}

@MainActor
final class FormsModel: ObservableObject {
    @Published var section = SettingsSection.general
    @Published var entries: [SettingsSection: [[String: String]]] = [:]
    @Published var values: [String: String] = [:]
    @Published var key = ""              // of the entry being edited, or typed for a new one
    @Published var adding = false
    @Published var editing = false
    @Published var message: (kind: Banner.Kind, text: String)?
    @Published var busy = false
    @Published var removing: [String: String]?   // waiting for the confirmation
    private var general: [String: String] = [:]

    var lenses: [(key: String, label: String)] {
        (entries[.lens] ?? []).filter { $0["alias_of"] == nil }
            .map { ($0["key"] ?? "", $0["model"] ?? $0["key"] ?? "") }
    }

    func load() async {
        let r = await Tool.run(["settings"])
        guard r.status == 0, let data = r.out.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            message = (.error, r.err.trimmingCharacters(in: .whitespacesAndNewlines)); return
        }
        general = obj["general"] as? [String: String] ?? [:]
        FilmLog.shared.use(general)
        for s in [SettingsSection.camera, .lens, .film, .filter] {
            entries[s] = obj[s.rawValue] as? [[String: String]] ?? []
        }
        if section == .general { values = general }
    }

    func show(_ new: SettingsSection) {
        section = new; editing = false; adding = false; message = nil
        values = new == .general ? general : [:]
    }

    func edit(_ entry: [String: String]) {
        values = entry; key = entry["key"] ?? ""; adding = false; editing = true; message = nil
    }

    func add() {
        values = section == .camera ? ["film_format": "6x6"] : section == .film ? ["type": "bw"] : [:]
        key = ""; adding = true; editing = true; message = nil
    }

    func save() async {
        if adding && (entries[section] ?? []).contains(where: { $0["key"]?.lowercased() == key.lowercased() }) {
            message = (.error, "There is already an entry with that name."); return
        }
        // Every field is sent, so a cleared one is removed from the file.
        let sent = Dictionary(uniqueKeysWithValues: section.fields.map { ($0.name, values[$0.name] ?? "") })
        guard let data = try? JSONSerialization.data(withJSONObject: sent),
              let json = String(data: data, encoding: .utf8) else { return }
        await run(["settings-set", section.rawValue, key, json], done: "Saved.")
    }

    func remove(_ entry: [String: String]) async {
        await run(["settings-remove", section.rawValue, entry["key"] ?? ""], done: "Removed.")
    }

    private func run(_ args: [String], done: String) async {
        busy = true; defer { busy = false }
        let r = await Tool.run(args)
        guard r.status == 0 else {
            message = (.error, r.err.trimmingCharacters(in: .whitespacesAndNewlines)); return
        }
        editing = false; adding = false
        await load()
        message = (.ok, done + " The previous file is kept as roll-profile.toml.bak.")
    }
}

struct SettingsView: View {
    @StateObject private var m = FormsModel()
    @ObservedObject private var filmLog = FilmLog.shared

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Picker("", selection: Binding(get: { m.section }, set: { m.show($0) })) {
                ForEach(SettingsSection.allCases, id: \.self) { Text($0.title).tag($0) }
            }.pickerStyle(.segmented).labelsHidden()
            if m.section == .advanced {
                ProfileFileView()
            } else {
                if m.section != .general { list }
                if m.section == .general || m.editing { form }
                if let msg = m.message { Banner(kind: msg.kind, text: msg.text) }
                Spacer(minLength: 0)
            }
        }
        .padding(14)
        .task { await m.load() }
        .confirmationDialog("Remove “\(m.removing?["key"] ?? "")” from your settings?",
                            isPresented: Binding(get: { m.removing != nil }, set: { if !$0 { m.removing = nil } })) {
            Button("Remove", role: .destructive) {
                if let entry = m.removing { Task { await m.remove(entry) } }
            }
        }
        .onChange(of: m.section) { if m.section != .advanced { Task { await m.load() } } }
    }

    private var list: some View {
        VStack(alignment: .leading, spacing: 6) {
            ScrollView {
                VStack(spacing: 0) {
                    ForEach(m.entries[m.section] ?? [], id: \.self) { entry in
                        HStack {
                            Text(entry["model"] ?? entry["name"] ?? (entry["alias_of"].map { "other spelling of \($0)" } ?? ""))
                            Text(entry["key"] ?? "").foregroundStyle(.secondary).font(.callout)
                            Spacer()
                            Button("Edit") { m.edit(entry) }
                            Button("Remove", role: .destructive) { m.removing = entry }
                        }
                        .padding(.vertical, 3).padding(.horizontal, 8).disabled(m.busy)
                        Divider()
                    }
                }
            }
            .frame(maxHeight: m.editing ? 180 : .infinity)
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.3)))
            Button("Add…") { m.add() }.disabled(m.busy)
        }
    }

    private var form: some View {
        VStack(alignment: .leading, spacing: 6) {
            if m.section != .general {
                if m.adding {
                    row(m.section.keyHint) { TextField("", text: $m.key).textFieldStyle(.roundedBorder).frame(width: 300) }
                } else {
                    Text("Editing “\(m.key)”").font(.headline)
                }
            }
            ForEach(m.section.fields, id: \.name) { field in
                row(field.label) {
                    control(field)
                    if field.name == "copyright" { Text(copyrightHint).font(.caption).foregroundStyle(.secondary) }
                }
            }
            HStack {
                Button("Save") { Task { await m.save() } }.buttonStyle(.borderedProminent)
                    .disabled(m.busy || (m.adding && m.key.trimmingCharacters(in: .whitespaces).isEmpty))
                if m.section != .general { Button("Cancel") { m.editing = false; m.adding = false } }
            }
        }
    }

    private func row<C: View>(_ label: String, @ViewBuilder _ content: () -> C) -> some View {
        HStack { Text(label).frame(width: 170, alignment: .leading); content() }
    }

    @ViewBuilder
    private func control(_ field: FieldSpec) -> some View {
        let value = Binding(get: { m.values[field.name] ?? "" }, set: { m.values[field.name] = $0 })
        switch field.kind {
        case .text, .number:
            TextField(field.hint, text: value).textFieldStyle(.roundedBorder).frame(width: field.kind == .number ? 90 : 300)
        case .toggle:
            Toggle("", isOn: Binding(get: { value.wrappedValue == "true" }, set: { value.wrappedValue = $0 ? "true" : "false" }))
                .labelsHidden()
        case .folder:
            Button("Choose…") {
                let panel = NSOpenPanel()
                panel.canChooseFiles = false
                panel.canChooseDirectories = true
                if panel.runModal() == .OK, let url = panel.url { value.wrappedValue = url.path }
            }
            Text(value.wrappedValue).font(.system(.callout, design: .monospaced)).lineLimit(1).truncationMode(.middle)
        case .format:
            Picker("", selection: value) { ForEach(filmFormats, id: \.self) { Text($0).tag($0) } }
                .labelsHidden().frame(width: 120, alignment: .leading)
        case .filmLog:
            Picker("", selection: value) { Text("afilm").tag("afilm"); Text("Exif Notes").tag("exifnotes") }
                .labelsHidden().frame(width: 180, alignment: .leading)
        case .filmType:
            Picker("", selection: value) { Text("Black and white").tag("bw"); Text("Colour").tag("colour") }
                .labelsHidden().frame(width: 180, alignment: .leading)
        case .lens:
            Picker("", selection: value) {
                Text("None").tag("")
                ForEach(m.lenses, id: \.key) { Text($0.label).tag($0.key) }
            }.labelsHidden().frame(width: 300, alignment: .leading)
        }
    }
}

// MARK: - Self test
//
// `Filmstamp --selftest R98` drives the real models headlessly against whatever repo the app
// points at (defaults key repoPath) and prints PASS/FAIL per check. It checks the process
// plumbing, the write gate, and the contact sheet and settings paths. It WRITES to the roll.

@MainActor
enum SelfTest {
    static var failures = 0
    static func check(_ ok: Bool, _ what: String) {
        print((ok ? "PASS  " : "FAIL  ") + what)
        if !ok { failures += 1 }
    }

    static func run(_ roll: String) async -> Bool {
        let probs = Tool.problems()
        check(probs.isEmpty, "environment ready \(probs)")

        let m = StampModel()
        m.roll = roll
        check(!m.canWrite, "write disabled before any check")
        await m.refresh()
        check(m.exportPath != nil && m.folderPath != nil, "resolved export and folder: \(m.exportPath ?? "-") | \(m.folderPath ?? "-")")
        check(m.checkOK, "check (dry run) passed: \(m.checkText)")
        check(m.reviewURL != nil && FileManager.default.fileExists(atPath: m.reviewURL?.path ?? ""), "review page produced: \(m.reviewURL?.lastPathComponent ?? "-")")
        check(m.canWrite, "write enabled after a passed check")

        m.roll = "R9"                       // an input changes ...
        m.rollEdited()
        check(!m.canWrite, "write disabled again the moment the input changes")
        m.roll = roll
        m.rollEdited()
        check(!m.canWrite, "write still disabled until re-checked")
        for _ in 0..<40 where !m.canWrite { try? await Task.sleep(nanoseconds: 250_000_000) }
        check(m.canWrite, "write enabled again after the automatic re-check")

        await m.write(force: false)
        check(m.outcome?.kind == .ok, "write verified: \(m.outcome?.text.replacingOccurrences(of: "\n", with: " / ") ?? "-")")
        check(!m.canWrite, "write disabled after writing (no double write)")

        let pos = PositivesModel()
        pos.roll = roll
        pos.rollEdited()
        for _ in 0..<40 where pos.log.isEmpty && pos.message.kind != .error {
            try? await Task.sleep(nanoseconds: 250_000_000)
        }
        check(!pos.log.isEmpty && pos.message.kind != .error, "positives: dry run ran: \(pos.message.text)")
        check(pos.canMove == (pos.pending > 0), "positives: Move enabled only when there is something to move")

        let s = SheetModel()
        s.roll = roll
        s.rollEdited()
        try? await Task.sleep(nanoseconds: 1_500_000_000)
        check(s.folder != nil, "sheet: folder resolved")
        await s.make(replace: false)
        check(s.pdfURL != nil, "sheet made: \(s.message.text.replacingOccurrences(of: "\n", with: " / "))")
        await s.make(replace: false)
        check(s.canReplace && s.message.kind == .error, "sheet: second run is refused and offers Replace")

        let st = SettingsModel()
        st.load()
        check(!st.text.isEmpty, "settings: profile loaded")
        check(await st.validate(), "settings: shipped profile validates")
        st.text = "[time\n"
        check(await !st.validate(), "settings: broken TOML is rejected")
        return failures == 0
    }
}

// MARK: - App

@main
struct FilmstampApp: App {
    init() {
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--selftest"), i + 1 < args.count {
            let roll = args[i + 1]
            Task { @MainActor in
                let ok = await SelfTest.run(roll)
                print(ok ? "ALL PASSED" : "FAILURES: \(SelfTest.failures)")
                exit(ok ? 0 : 1)
            }
        }
    }

    var body: some Scene {
        WindowGroup("Filmstamp") {
            RootView().frame(minWidth: 980, minHeight: 720)
        }
    }
}

/// Tabs in workflow order (Positives comes before Stamp); the window opens on Stamp, since
/// most rolls are black and white and skip Positives.
struct RootView: View {
    @StateObject private var tab = Local("stamp")
    @StateObject private var needsSetup = Local(RootView.settingsMissing)
    /// The tool is there but there are no settings yet.
    private static var settingsMissing: Bool {
        Tool.problems().isEmpty && !FileManager.default.fileExists(atPath: Tool.profile.path)
    }
    var body: some View {
        Group {
            if needsSetup.value { SetupView { needsSetup.value = false } } else { tabs }
        }
        // Locating the tool's folder can be what makes setup possible.
        .onReceive(NotificationCenter.default.publisher(for: repoChanged)) { _ in
            needsSetup.value = RootView.settingsMissing
        }
    }
    private var tabs: some View {
        TabView(selection: $tab.value) {
            PositivesView().tabItem { Label("Positives", systemImage: "arrow.up.doc") }.tag("positives")
            StampView().tabItem { Label("Stamp", systemImage: "film") }.tag("stamp")
            SheetView().tabItem { Label("Contact sheet", systemImage: "square.grid.3x3") }.tag("sheet")
            FillView().tabItem { Label("Fill", systemImage: "tag") }.tag("fill")
            SettingsView().tabItem { Label("Settings", systemImage: "gearshape") }.tag("settings")
        }
        .task { await FilmLog.shared.load() }
    }
}
