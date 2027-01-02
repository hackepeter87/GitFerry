#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/utsname.h>

int uname(struct utsname *value)
{
    int (*system_uname)(struct utsname *) = dlsym(RTLD_NEXT, "uname");
    int result = system_uname(value);
    if (result == 0)
        strcpy(value->release, "3.10.108");
    return result;
}

int open(const char *path, int flags, ...)
{
    int (*system_open)(const char *, int, ...) = dlsym(RTLD_NEXT, "open");
    if (getenv("GITFERRY_LEGACY_ENTROPY_DENIED") != NULL &&
        strcmp(path, "/dev/urandom") == 0) {
        errno = EACCES;
        return -1;
    }
    if ((flags & O_CREAT) != 0) {
        va_list args;
        va_start(args, flags);
        int mode = va_arg(args, int);
        va_end(args);
        return system_open(path, flags, mode);
    }
    return system_open(path, flags);
}
