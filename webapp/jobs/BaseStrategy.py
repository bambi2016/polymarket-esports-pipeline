from abc import ABC, abstractmethod

class BaseStrategy(ABC):
    @abstractmethod
    def run(self, data):
        """子类必须实现这个方法"""
        pass

    def common_logic(self):
        """模板方法里的公共逻辑，所有子类复用"""
        print("【公共模板逻辑】前置处理")


# ✅ 实现了抽象方法
class GoodStrategy(BaseStrategy):
    def run(self, data):
        print(f"【GoodStrategy】执行 run，data={data}")


# ❌ 没有实现抽象方法 run
class BadStrategy(BaseStrategy):
    # 故意不写 run
    def common_logic(self):
        print("Bad 自己重写了公共方法，但没实现 run")
        print("Bad 自己重写了公共方法，但没实现 run")
        print("Bad 自己重写了公共方法，但没实现 run")

class Hello(BaseStrategy):
    # 故意不写 run
    def common_logic(self):
        print("Bad 自己重写了公共方法，但没实现 run")
        print("Bad 自己重写了公共方法，但没实现 run")
        print("Bad 自己重写了公共方法，但没实现 run")

if __name__ == "__main__":
    # 正常可用
    good = GoodStrategy()
    good.common_logic()
    good.run("test data")

    # 下面这一行会报错！
    # TypeError: Can't instantiate abstract class BadStrategy with abstract method run
    bad = BadStrategy()
