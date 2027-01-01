#include <dlfcn.h>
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
