#include <stdio.h>
#include <stdlib.h>

struct seq {
	unsigned long *s;
	unsigned long i;
	unsigned long len;
};

void addel(struct seq *s, unsigned long l) {
	if (s->i == s->len) {
		s->s = realloc(s->s, (s->len * 1.2) * sizeof(unsigned long));
		s->len = s->len * 1.2;
	}
        s->s[s->i++] = l;
}

int xfind(struct seq *s, unsigned long v) {
	for (unsigned long i = 0; i < s->i; i++) {
		if (s->s[i] == v)
			return 1;
	}
	return 0;
}

int xcount(struct seq *s, unsigned long v) {
	int count = 0;
	for (unsigned long i = 0; i < s->i; i++) {
		if (s->s[i] == v)
			count++;
	}
	return count;
}

void xinit(struct seq *s, unsigned long len) {
	free(s->s);
	s->len = len;
	s->i = 0;
	s->s = calloc(len, sizeof(unsigned long));
}

int main(int argc, char *argv[])
{
	struct seq s = {};
	unsigned long seqlen, seqlen2;
	unsigned long base;
	unsigned long v;
	unsigned long tgt = atol(argv[1]);
	int i;
	int count = 0;

	for (seqlen = 1; seqlen < 260001; seqlen++) {
		xinit(&s, 1024);
		seqlen2 = seqlen * seqlen;
		for (base = 5; base < 1566001; base++) {
#if 0
			v = (base + seqlen + seqlen) * (base + seqlen + seqlen);	// x^2
			v -= (base + seqlen) * (base + seqlen);				// y^2
			v -= (base) * (base);						// z^2
#endif

			unsigned long altv = 3 * (seqlen * seqlen);
			altv += 2 * (base * (2 * seqlen));
			altv -= 2 * (base * seqlen);
			altv -= (base * base);
			
//			addel(&s, v);
//			if (v != altv) printf(":::BAD::: %lu %lu\n", v, altv);
		//	if (altv == tgt) printf("x %lu y %lu z %lu\n", (base + seqlen + seqlen), (base + seqlen), (base));
			if (altv == tgt) count++;
		}
	}
	printf("%d\n", count);
out:
	return 0;
}
