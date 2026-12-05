.PHONY: install uninstall test

install:
	./install.sh

uninstall:
	./uninstall.sh

test:
	python3 test-failpaths.py
	python3 test-render.py
	python3 test-profile.py
	python3 test-windows.py
