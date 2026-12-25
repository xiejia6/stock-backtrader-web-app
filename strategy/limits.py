"""独立脚本进程的资源边界。只允许受信管理员维护脚本。"""

import ctypes
import os
import sys

MEMORY = 1024**3


def _windows_job():
    from ctypes import c_size_t, c_ulonglong, wintypes

    class Limits(ctypes.Structure):
        _fields_ = [
            ("process_time", c_ulonglong),
            ("job_time", c_ulonglong),
            ("flags", wintypes.DWORD),
            ("minimum", c_size_t),
            ("maximum", c_size_t),
            ("active", wintypes.DWORD),
            ("affinity", c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
            ("io", c_ulonglong * 6),
            ("memory", c_size_t),
            ("job_memory", c_size_t),
            ("peak", c_size_t),
            ("job_peak", c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    job = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
    limits = Limits()
    limits.flags = 0x100 | 0x8 | 0x2  # PROCESS_MEMORY, ACTIVE_PROCESS, PROCESS_TIME
    limits.memory = MEMORY
    limits.active = 1
    limits.process_time = 45 * 10**7
    if not job or not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.AssignProcessToJobObject(job, wintypes.HANDLE(-1)):
        raise ctypes.WinError(ctypes.get_last_error())


def _linux_filter():
    # 在库加载完成后锁住文件、网络和子进程。默认拒绝未列出的系统调用。
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x00050001))  # SCMP_ACT_ERRNO(EPERM)
    if not ctx:
        raise RuntimeError("seccomp 初始化失败")
    allowed = """read write close fstat lseek brk mmap mremap munmap mprotect madvise
        futex sched_yield clock_gettime clock_nanosleep gettimeofday time getrandom
        rt_sigreturn rt_sigaction rt_sigprocmask sigaltstack getpid gettid getppid
        getrusage getuid geteuid getgid getegid sched_getaffinity exit exit_group"""
    for name in allowed.split():
        number = lib.seccomp_syscall_resolve_name(name.encode())
        if number >= 0 and lib.seccomp_rule_add(ctx, 0x7FFF0000, number, 0):
            raise RuntimeError("seccomp 规则失败")
    if lib.seccomp_load(ctx):
        raise RuntimeError("seccomp 加载失败")
    lib.seccomp_release(ctx)


def restrict():
    if os.name == "nt":
        _windows_job()
    elif sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (45, 45))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
        _linux_filter()
    else:
        raise RuntimeError("暂不支持当前脚本执行环境")

    def audit(event, args):
        if event == "open" or event.startswith(("socket.", "os.", "subprocess.", "ctypes.", "winreg.", "shutil.")):
            raise PermissionError("策略不可访问外部资源")

    sys.addaudithook(audit)
