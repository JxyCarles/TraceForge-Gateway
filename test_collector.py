"""Compatibility launcher. Discovery runs the migrated suite under tests/."""

if __name__ == "__main__":
    import unittest

    unittest.main(module="tests.test_collector", verbosity=2)
