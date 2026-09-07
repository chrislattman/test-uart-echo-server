default:
	gcc -Wall -Wextra -pedantic -std=c17 -o posix_client posix_client.c

clean:
	rm -f posix_client
