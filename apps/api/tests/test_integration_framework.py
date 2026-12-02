"""集成测试框架主入口，运行所有集成测试用例。

测试分类：
1. 端到端集成测试 (test_end_to_end.py)
2. 性能测试 (test_performance.py)
3. 记忆合规性测试 (test_memory_compliance.py)
4. API 契约测试 (test_*.py 已有)
5. DoD 测试 (test_dod_tasks.py 已有)
"""
from __future__ import annotations

import os
import sys
import unittest
import argparse
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).parent.parent.parent))


class IntegrationTestRunner:
    """集成测试运行器"""

    def __init__(self):
        self.runner = unittest.TextTestRunner(verbosity=2)
        self.loaded_tests = []

    def load_tests(self):
        """加载所有测试"""
        test_dir = str(Path(__file__).parent)
        pattern = "test_*.py"

        try:
            import glob
            test_modules = [os.path.basename(f)[:-3] for f in glob.glob(os.path.join(test_dir, pattern))]
        except Exception:
            test_modules = ["test_end_to_end", "test_performance", "test_memory_compliance"]

        for module_name in test_modules:
            if module_name in sys.modules:
                continue

            try:
                fully_qualified = f"apps.api.tests.{module_name}"
                module = __import__(fully_qualified, fromlist=[module_name])

                # 在模块中找到测试类
                for attr_name, value in module.__dict__.items():
                    if isinstance(value, type) and issubclass(value, unittest.TestCase):
                        self.loaded_tests.append(value())

            except Exception as e:
                print(f"加载测试模块 {module_name} 失败: {e}")

    def run_tests(self, filter_pattern: str = None, parallel: bool = False):
        """运行测试"""
        loader = unittest.TestLoader()

        # 如果 filter_pattern 存在，只运行匹配的名称
        if filter_pattern:
            for test_class in self.loaded_tests[:]:
                if not any(filter_pattern in name for name in test_class._testMethodName):
                    self.loaded_tests.remove(test_class)

        suite = unittest.TestSuite()

        for test_class in self.loaded_tests:
            # 获取测试方法
            test_methods = [m for m in dir(test_class) if m.startswith('test_')]
            for method in test_methods:
                if filter_pattern and filter_pattern not in method:
                    continue
                suite.addTest(test_class(method))

        # 执行测试
        return self.runner.run(suite)


def main():
    parser = argparse.ArgumentParser(description='SciLoop 集成测试框架')
    parser.add_argument('--filter', type=str, help='测试名称过滤', default=None)
    parser.add_argument('--unit-tests', type=bool, help='仅运行单元测试', default=False)
    parser.add_argument('--e2e', type=bool, help='运行端到端测试', default=False)
    parser.add_argument('--performance', type=bool, help='运行性能测试', default=False)
    parser.add_argument('--memory', type=bool, help='运行记忆合规测试', default=False)
    parser.add_argument('--coverage', type=bool, help='生成覆盖率报告', default=False)

    args = parser.parse_args()

    runner = IntegrationTestRunner()
    runner.load_tests()

    # 根据参数过滤测试
    if args.e2e:
        runner.loaded_tests = [t for t in runner.loaded_tests if 'e2e' in t.__class__.__name__ or 'EndToEnd' in type(t).__name__]
    elif args.performance:
        runner.loaded_tests = [t for t in runner.loaded_tests if 'Perf' in type(t).__name__ or 'Performance' in t.__class__.__name__]
    elif args.memory:
        runner.loaded_tests = [t for t in runner.loaded_tests if 'Memory' in type(t).__name__ or 'Memory' in t.__class__.__name__]
    elif args.unit_tests:
        # 仅运行单元测试（已有 test_*.py 中的单元/集成测试）
        pass

    # 运行测试
    result = runner.run_tests(filter_pattern=args.filter)

    # 生成覆盖率报告
    if args.coverage:
        try:
            import coverage
            cov = coverage.Coverage()
            cov.start()
            # 执行测试会在这里
            # cov.stop()
            cov.save()
            cov.report(show_missing=True)
        except Exception as e:
            print(f"生成覆盖率报告失败: {e}")

    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
