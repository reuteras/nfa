install: install-packages static tmp

all: run

apt-install:
	sudo apt install -y curl

install-packages:
	uv sync --frozen

static:
	mkdir -p static
	cd static && curl -fsSLO https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.18.2/swagger-ui-bundle.js
	cd static && curl -fsSLO https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.18.2/swagger-ui.css
	cd static && curl -fsSLO https://cdn.jsdelivr.net/npm/redoc@2.1.5/bundles/redoc.standalone.js

tmp:
	mkdir -p tmp

run:
	. .venv/bin/activate && uvicorn main:app --port 5001 --host 0.0.0.0

development:
	. .venv/bin/activate && uvicorn main:app --port 5001 --reload

pylint:
	. .venv/bin/activate && pylint main.py

clean:
	rm -rf tmp __pycache__/

distclean: clean
	rm -rf .venv static
