default:
	gcc -Wall -Wextra -pedantic -std=c17 -o posix_client posix_client.c

windows:
	gcc -Wall -Wextra -pedantic -std=c17 -o win_client win_client.c

clean:
	rm -f *_client
