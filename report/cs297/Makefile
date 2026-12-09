.PHONY: all figures clean

all: CS297_Report.pdf

figures:
	cd ../.. && python3 report/cs297/scripts/cost_model.py
	cd ../.. && PYTHONPATH=. python3 report/cs297/scripts/d3_ewma.py

CS297_Report.pdf: main.tex references.bib chapters/*.tex
	latexmk -pdf -interaction=nonstopmode -halt-on-error main.tex
	cp main.pdf CS297_Report.pdf

clean:
	latexmk -C main.tex
