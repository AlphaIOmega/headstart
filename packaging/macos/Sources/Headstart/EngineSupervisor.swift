import Darwin
import Foundation
import HeadstartCore

/// Starts the engine, checks it is the one it started, restarts it after a crash (with backoff), and stops it.
/// Everything here runs on the main queue except the pipe reader, which hands lines back to the main queue.
final class EngineSupervisor {
    enum State: String { case starting, running, restarting, stopped, failed }

    private(set) var state: State = .stopped
    private(set) var port: Int?
    private(set) var instance: String?
    private(set) var phoneOn = false
    private(set) var publicURL = ""
    private(set) var lastProblem = ""

    var onState: (State) -> Void = { _ in }

    private let keyHex: String?
    private let backoff = Backoff()
    private var pid: pid_t = 0
    private var toEngine: Int32 = -1                 // write end of the engine's stdin
    private var procSource: DispatchSourceProcess?
    private var readyTimer: DispatchWorkItem?
    private var killTimers: [DispatchWorkItem] = []
    private var pending: [Int: (EngineEvent?) -> Void] = [:]
    private var nextID = 1
    private var stopping = false
    private var stopWaiters: [() -> Void] = []
    private var restartAfterStop = false
    private var generation = 0                       // ignores events from an engine that has been replaced

    static let readyTimeout: TimeInterval = 120
    static let stopGrace: TimeInterval = 10
    static let stopKill: TimeInterval = 15

    init(keyHex: String?) {
        self.keyHex = keyHex
    }

    // ---- lifecycle -----------------------------------------------------------------------------------

    func start() {
        guard pid == 0 else { return }
        stopping = false
        spawn()
    }

    /// Stop, forget earlier crashes, start again (the menu's "Restart engine", and after phone access changes).
    func restart() {
        backoff.reset()
        if pid == 0 {
            if state != .starting { spawn() }
            return
        }
        restartAfterStop = true
        stop {}
    }

    /// Ask the engine to stop; SIGTERM after 10 s; SIGKILL to its whole process group after 15 s.
    func stop(_ done: @escaping () -> Void) {
        guard pid != 0 else {
            if !restartAfterStop { set(.stopped) }
            done()
            return
        }
        stopWaiters.append(done)
        if stopping { return }
        stopping = true
        readyTimer?.cancel()
        Log.info("stopping the engine (pid \(pid))")
        send(Control.commandLine("stop"))
        closeToEngine()                               // end of file also means stop
        let target = pid
        let term = DispatchWorkItem { [weak self] in
            guard let self, self.pid == target else { return }
            Log.warn("the engine did not stop within \(Int(Self.stopGrace)) s; sending SIGTERM")
            kill(target, SIGTERM)
        }
        let hard = DispatchWorkItem { [weak self] in
            guard let self, self.pid == target else { return }
            Log.error("the engine did not stop; killing its process group")
            killGroup(target)
        }
        killTimers = [term, hard]
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.stopGrace, execute: term)
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.stopKill, execute: hard)
    }

    // ---- commands ------------------------------------------------------------------------------------

    /// Send a command and get its reply (nil on timeout or if the engine goes away first).
    func request(_ cmd: String, fields: [String: Any] = [:], timeout: TimeInterval = 30,
                 _ completion: @escaping (EngineEvent?) -> Void) {
        guard pid != 0, toEngine >= 0, !stopping else { completion(nil); return }
        let id = nextID
        nextID += 1
        pending[id] = completion
        send(Control.commandLine(cmd, id: id, fields: fields))
        DispatchQueue.main.asyncAfter(deadline: .now() + timeout) { [weak self] in
            if let c = self?.pending.removeValue(forKey: id) { c(nil) }
        }
    }

    // ---- spawning ------------------------------------------------------------------------------------

    private func spawn() {
        let exe = AppPaths.engineExecutable
        guard FileManager.default.isExecutableFile(atPath: exe.path) else {
            lastProblem = "the engine program is missing from the app (\(exe.path))"
            Log.error(lastProblem)
            set(.failed)
            return
        }
        set(state == .restarting ? .restarting : .starting)
        generation += 1
        let gen = generation
        port = nil
        instance = nil

        var inPipe: [Int32] = [-1, -1]                 // [engine reads, app writes]
        var evPipe: [Int32] = [-1, -1]                 // [app reads, engine writes]
        guard pipe(&inPipe) == 0 else { return spawnFailed("pipe failed: \(errno)") }
        guard pipe(&evPipe) == 0 else {
            close(inPipe[0]); close(inPipe[1])
            return spawnFailed("pipe failed: \(errno)")
        }
        for fd in [inPipe[1], evPipe[0]] { _ = fcntl(fd, F_SETFD, FD_CLOEXEC) }   // the app's ends stay here

        var actions: posix_spawn_file_actions_t?
        posix_spawn_file_actions_init(&actions)
        defer { posix_spawn_file_actions_destroy(&actions) }
        posix_spawn_file_actions_adddup2(&actions, inPipe[0], 0)
        posix_spawn_file_actions_addopen(&actions, 1, "/dev/null", O_WRONLY, 0)
        posix_spawn_file_actions_addopen(&actions, 2, AppPaths.engineStderr.path, O_WRONLY | O_CREAT | O_APPEND, 0o600)
        posix_spawn_file_actions_adddup2(&actions, evPipe[1], 3)

        var attr: posix_spawnattr_t?
        posix_spawnattr_init(&attr)
        defer { posix_spawnattr_destroy(&attr) }
        // Own process group (so its browsers and AI tools can be stopped together); only descriptors 0-3
        // are inherited (CLOEXEC_DEFAULT); default signal handling and an empty mask.
        let flags = POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK
        posix_spawnattr_setflags(&attr, Int16(flags))
        posix_spawnattr_setpgroup(&attr, 0)
        var all = sigset_t(), none = sigset_t()
        sigfillset(&all)
        sigemptyset(&none)
        posix_spawnattr_setsigdefault(&attr, &all)
        posix_spawnattr_setsigmask(&attr, &none)

        let args = [exe.path, "--engine", "--control"]
        let env = Self.engineEnvironment()
        var child: pid_t = 0
        let rc = withCStrings(args) { argv in
            withCStrings(env) { envp in posix_spawn(&child, exe.path, &actions, &attr, argv, envp) }
        }
        close(inPipe[0])
        close(evPipe[1])
        guard rc == 0 else {
            close(inPipe[1]); close(evPipe[0])
            return spawnFailed("could not start the engine: \(String(cString: strerror(rc)))")
        }
        pid = child
        toEngine = inPipe[1]
        Log.info("engine started (pid \(child))")
        send(Control.keyLine(keyHex))
        startReader(fd: evPipe[0], generation: gen)
        watchExit(pid: child, generation: gen)

        let timer = DispatchWorkItem { [weak self] in
            guard let self, self.generation == gen, self.state != .running, self.pid == child else { return }
            self.lastProblem = "the engine did not become ready within \(Int(Self.readyTimeout)) s"
            Log.error(self.lastProblem)
            killGroup(child)
        }
        readyTimer = timer
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.readyTimeout, execute: timer)
    }

    private func spawnFailed(_ why: String) {
        lastProblem = why
        Log.error(why)
        crashed()
    }

    /// The app's environment minus anything that changes how Python or the dynamic linker load code.
    static func engineEnvironment() -> [String] {
        ProcessInfo.processInfo.environment
            .filter { k, _ in !k.hasPrefix("PYTHON") && !k.hasPrefix("DYLD_") && k != "HEADSTART_CONFIG" }
            .map { "\($0.key)=\($0.value)" }
            .sorted()
    }

    private func startReader(fd: Int32, generation gen: Int) {
        let t = Thread { [weak self] in
            var lb = LineBuffer()
            var reported = 0
            var buf = [UInt8](repeating: 0, count: 16 * 1024)
            while true {
                let n = read(fd, &buf, buf.count)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { break }
                let lines = lb.feed(Data(buf[0..<n]))
                let dropped = lb.oversized - reported
                reported = lb.oversized
                if lines.isEmpty && dropped == 0 { continue }
                DispatchQueue.main.async {
                    guard let self, self.generation == gen else { return }
                    if dropped > 0 { Log.warn("dropped an over-long line from the engine") }
                    for line in lines { self.handle(line) }
                }
            }
            close(fd)
        }
        t.name = "engine-events"
        t.start()
    }

    private func watchExit(pid child: pid_t, generation gen: Int) {
        let src = DispatchSource.makeProcessSource(identifier: child, eventMask: .exit, queue: .main)
        src.setEventHandler { [weak self] in
            // While the engine is a zombie its pid (and group id) cannot be reused: clear out anything left in
            // its process group first, then reap it.
            killGroup(child)
            var status: Int32 = 0
            _ = waitpid(child, &status, 0)
            src.cancel()
            self?.exited(pid: child, status: status, generation: gen)
        }
        procSource = src
        src.resume()
    }

    // ---- events --------------------------------------------------------------------------------------

    private func handle(_ line: Data) {
        guard let event = EngineEvent.parse(line) else {
            Log.warn("dropped a malformed line from the engine (\(line.count) bytes)")
            return
        }
        switch event {
        case let .listening(port, instance, version, phone, url):
            Log.info("engine \(version) listening on port \(port)")
            self.phoneOn = phone
            self.publicURL = url
            confirmHealth(port: port, instance: instance)
        case let .reply(id, _, _):
            pending.removeValue(forKey: id)?(event)
        case .stopping:
            break
        case let .unknown(name):
            Log.info("ignoring engine event \(name)")
        }
    }

    /// The dashboard on `port` answers /health with the instance id the engine announced: it is our engine,
    /// not another program on that port (the owner's own daemon, say).
    private func confirmHealth(port p: Int, instance inst: String, attempt: Int = 0) {
        guard let url = LinkPolicy.dashboardURL(port: p, path: "/health") else { return }
        let gen = generation
        Self.health(url: url) { [weak self] reported in
            guard let self, self.generation == gen, !self.stopping else { return }
            if reported == inst {
                self.readyTimer?.cancel()
                self.port = p
                self.instance = inst
                self.lastProblem = ""
                self.set(.running)
            } else if attempt < 10 {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                    self.confirmHealth(port: p, instance: inst, attempt: attempt + 1)
                }
            } else {
                self.lastProblem = "port \(p) answered, but not as the engine this app started"
                Log.error(self.lastProblem)
                killGroup(self.pid)
            }
        }
    }

    static func health(url: URL, _ done: @escaping (String?) -> Void) {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]           // a browsing proxy must never see local traffic
        cfg.timeoutIntervalForRequest = 3
        let session = URLSession(configuration: cfg)
        session.dataTask(with: url) { data, response, _ in
            var inst: String?
            if (response as? HTTPURLResponse)?.statusCode == 200, let data,
               let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                inst = obj["instance"] as? String
            }
            session.finishTasksAndInvalidate()
            DispatchQueue.main.async { done(inst) }
        }.resume()
    }

    private func exited(pid child: pid_t, status: Int32, generation gen: Int) {
        guard child == pid else { return }
        let code = (status & 0x7f) == 0 ? "exit \((status >> 8) & 0xff)" : "signal \(status & 0x7f)"
        Log.info("engine (pid \(child)) ended: \(code)")
        pid = 0
        closeToEngine()
        readyTimer?.cancel()
        killTimers.forEach { $0.cancel() }
        killTimers = []
        port = nil
        instance = nil
        let waiting = pending
        pending = [:]
        waiting.values.forEach { $0(nil) }
        if stopping {
            stopping = false
            let waiters = stopWaiters
            stopWaiters = []
            if restartAfterStop {
                restartAfterStop = false
                set(.restarting)
                spawn()
            } else {
                set(.stopped)
            }
            waiters.forEach { $0() }
            return
        }
        if lastProblem.isEmpty { lastProblem = "the engine stopped unexpectedly (\(code))" }
        crashed()
    }

    private func crashed() {
        guard let delay = backoff.recordCrash() else {
            Log.error("the engine failed to start several times; giving up until Restart engine")
            set(.failed)
            return
        }
        set(.restarting)
        Log.info("restarting the engine in \(Int(delay)) s")
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, self.pid == 0, self.state == .restarting, !self.stopping else { return }
            self.spawn()
        }
    }

    // ---- plumbing ------------------------------------------------------------------------------------

    private func send(_ data: Data) {
        guard toEngine >= 0 else { return }
        data.withUnsafeBytes { raw in
            var off = 0
            while off < raw.count {
                let n = write(toEngine, raw.baseAddress! + off, raw.count - off)
                if n < 0 {
                    if errno == EINTR { continue }
                    Log.warn("could not write to the engine: \(String(cString: strerror(errno)))")
                    return
                }
                off += n
            }
        }
    }

    private func closeToEngine() {
        if toEngine >= 0 {
            close(toEngine)
            toEngine = -1
        }
    }

    private func set(_ s: State) {
        guard s != state else { return }
        state = s
        onState(s)
    }
}

/// SIGKILL to a process group. Refuses 0 and 1, which would mean this app's own group or every process.
func killGroup(_ group: pid_t) {
    guard group > 1 else { return }
    killpg(group, SIGKILL)
}

/// Runs `body` with a NULL-terminated C array of the strings, valid only inside `body`.
func withCStrings<R>(_ strings: [String], _ body: ([UnsafeMutablePointer<CChar>?]) -> R) -> R {
    var ptrs: [UnsafeMutablePointer<CChar>?] = strings.map { strdup($0) }
    ptrs.append(nil)
    defer { ptrs.forEach { free($0) } }
    return body(ptrs)
}
