#include <stdint.h>
#include <stdio.h>

int main(int argc, char *argv[]) {
	unsigned long seqlen, base;

	#pragma omp parallel for
	for (int i = 1155; i < 1156; i++) {
		unsigned int count = 0;
            	for (base = 5; base < 1566000; base++) {
			unsigned long target = i + (base * base);
    			for (seqlen = 1; seqlen < 2610000; seqlen++) {
				unsigned long v = 0;
                        	v = (base + seqlen + seqlen) * (base + seqlen + seqlen);        // x^2
                        	v -= (base + seqlen) * (base + seqlen);                         // y^2
                    //    	v -= (base) * (base);                                           // z^2

                        	if (v == target)
					count++;
                        	if (count > 10)
                            		goto out;
            		}
    		}
out:
		if (count == 10)
			printf("%d\n", i);
	}
}
