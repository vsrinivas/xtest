#include <stdio.h>
#include <string.h>
#include <map> 


int ispalindrome(unsigned long x) {
	char buf[64] = {};
	int digs;
	int i;
	sprintf(buf, "%lu", x);
	digs = strlen(buf);
	for (i = 0; i < digs/2; i++) {
		if (buf[i] != buf[digs - i-1]) {
			return 0;
		}
	}
	return 1;
}

std::map<unsigned long, int> ir;

int main(int argc, char *argv[]) {
	unsigned long i, j;
	unsigned long v;

#pragma omp parallel for
	for (i = 2; i < 2000000; i++) {
		for (j = 2; j < 2000000; j++) {
			v = (i * i) + (j * j * j);
			if (!ispalindrome(v))
				continue;
			auto it = ir.find(v);
			if (it == ir.end()) {
				ir.insert(it, {v, 1});
				if (ir.size() == 5)
					break;
			} else {
				ir[v]++;
			}

		}
	}
	for (auto it = ir.begin(); it != ir.end(); ++it) {
		if (it->first == 4)
			printf("%d\n", it->second);
	}
}
