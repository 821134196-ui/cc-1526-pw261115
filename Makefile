.PHONY: help replay test compile clean transcript

PY ?= python3

help:
	@echo "opsconsole 运维控制台"
	@echo "  make replay     运行确定性故障重放（审批延迟→回执丢失→窗口结束→归档守卫）"
	@echo "  make transcript 运行重放并把完整记录写入 docs/replay-transcript.txt"
	@echo "  make test       运行 unittest 测试套件（8 个用例，含端到端重放）"
	@echo "  make compile    字节码编译检查"
	@echo "  make clean      清理运行产物与缓存"

replay:
	./replay.sh

transcript:
	./replay.sh > docs/replay-transcript.txt 2>&1
	@echo "transcript -> docs/replay-transcript.txt"

test:
	./run_tests.sh

compile:
	$(PY) -m py_compile opsconsole/*.py bin/testsvc tests/*.py

clean:
	rm -rf run .ops-work
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
