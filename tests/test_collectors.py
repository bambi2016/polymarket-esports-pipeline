"""采集器测试"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.collectors import PolymarketGammaCollector
from src.utils.database import Database


def test_gamma_api():
    """测试 Gamma API 连通性"""
    print("=== Testing Gamma API ===")
    collector = PolymarketGammaCollector()

    try:
        events = collector.get_events(active=True, limit=5)
        print(f"  Events found: {len(events)}")
        if events:
            print(f"  First event: {events[0].get('title', 'N/A')}")
        print("  PASS: Gamma API is working")
    except Exception as e:
        print(f"  FAIL: {e}")

    # 测试电竞赛事
    try:
        lol_events = collector.get_events_by_game("lol")
        dota2_events = collector.get_events_by_game("dota2")
        cs2_events = collector.get_events_by_game("cs2")
        print(f"  LoL events: {len(lol_events)}")
        print(f"  Dota2 events: {len(dota2_events)}")
        print(f"  CS2 events: {len(cs2_events)}")
        print("  PASS: Esports events accessible")
    except Exception as e:
        print(f"  FAIL: {e}")


def test_database():
    """测试数据库初始化"""
    print("\n=== Testing Database ===")
    db = Database()
    print(f"  Database path: {db.db_path}")
    print("  PASS: Database initialized")


if __name__ == "__main__":
    test_gamma_api()
    test_database()