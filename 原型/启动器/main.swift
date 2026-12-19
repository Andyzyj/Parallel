import AppKit

// Finder 由 Launch Services 防止多开。直接执行二进制时也不能启动第二个服务。
let lock = open(Bundle.main.executablePath!, O_RDONLY | O_CLOEXEC)
if lock < 0 { exit(1) }
if flock(lock, LOCK_EX | LOCK_NB) != 0 { exit(errno == EWOULDBLOCK ? 0 : 1) }
let app = NSApplication.shared
let delegate = Parallel()
app.delegate = delegate
app.run()
