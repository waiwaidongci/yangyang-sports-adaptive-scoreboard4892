.PHONY: test demo admission-demo run
test:
	python3 -m unittest
demo:
	python3 -m service demo
admission-demo:
	python3 -m service demo --scenario fixtures/admission-demo.json
run:
	python3 -m service serve
