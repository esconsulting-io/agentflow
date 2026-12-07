_CLASSES = {i: i for i in range(26)}


def classify(x):
    return _CLASSES.get(x, -1)
