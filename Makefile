PREFIX ?= /usr/local
DESTDIR ?=

.PHONY: install uninstall test

install:
	PREFIX='$(PREFIX)' DESTDIR='$(DESTDIR)' ./install.sh

uninstall:
	PREFIX='$(PREFIX)' ./uninstall.sh

test:
	python3 test-failpaths.py
	python3 test-boards.py
	python3 test-render.py
	python3 test-profile.py
	python3 test-windows.py
	python3 test-winrt.py
