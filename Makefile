PLUGIN   = amigocloud
FOLDER   = qgis-amigocloud-plugin
PROFILE ?= default
PLUGINS ?= $(HOME)/.local/share/QGIS/QGIS3/profiles/$(PROFILE)/python/plugins
PYTHON  ?= python3

.PHONY: help test package install clean

help:
	@echo "make test      run the tests (needs QGIS; the server tests also need docker)"
	@echo "make package   build $(PLUGIN).zip for the QGIS plugin manager"
	@echo "make install   install into the QGIS profile '$(PROFILE)' (set PROFILE or PLUGINS)"
	@echo "make clean     remove built files"

test:
	QT_QPA_PLATFORM=offscreen $(PYTHON) -m unittest discover -s tests -t . -p "test_*.py"

package:
	$(PYTHON) scripts/package.py

install: package
	mkdir -p "$(PLUGINS)"
	rm -rf "$(PLUGINS)/$(FOLDER)"
	$(PYTHON) -m zipfile -e $(PLUGIN).zip "$(PLUGINS)"

clean:
	rm -f $(PLUGIN).zip
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
