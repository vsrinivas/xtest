#define _XOPEN_SOURCE 700
#include <sys/types.h>
#include <sys/stat.h>

#include <algorithm>
#include <libgen.h>
#include <dirent.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <limits.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <strings.h>
#include <fcntl.h>
#include <ftw.h>
#include <string.h>
#include <stdint.h>

size_t read_blocks = 0;
size_t same_blocks = 0;

static int cmp(const char *path, const char *dst) {
	int sf = open(path, O_RDONLY);
	if (sf == -1)
		return -1;
	struct stat sb;
	fstat(sf, &sb);

        char* p = (char *) mmap(0, sb.st_size, PROT_READ, MAP_SHARED, sf, 0);
        if (p == MAP_FAILED) {
                close(sf);
                return -1;
        }
	madvise(p, sb.st_size, MADV_SEQUENTIAL);

	int df = open(dst, O_RDONLY);
	if (df == -1) {
		printf("openat: %d\n", errno);
		munmap(p, sb.st_size);
		close(sf);
		return -1;
	}
	struct stat dstat;
	fstat(df, &dstat);
	size_t go = std::min(sb.st_size, dstat.st_size);

	#define UNIT (8192ul)
	char tmpbuf[UNIT];
	size_t start;
	for (start = 0; start < go; start += UNIT) {
		size_t by = std::min(UNIT, go - start);
		bzero(tmpbuf, UNIT);
		ssize_t rc1 = pread(df, tmpbuf, by, start);
		if (rc1 != by) { printf("READ? off %lu\n", start); return -1; }
		read_blocks++;
		int diff = memcmp(tmpbuf, &p[start], by);
		if (diff == 0) {
			same_blocks++;
		}
		readahead(df, start + by, UNIT);
	}

	munmap(p, sb.st_size);
	close(sf);
	close(df);
	return 0;
} 

int main(int argc, char *argv[])
{
	int i;

	if (argc != 3)
		return -1;
	i = cmp(argv[1], argv[2]);
	printf("read blocks %lu\n", read_blocks);
	printf("same blocks %lu\n", same_blocks);
	return i;
}
