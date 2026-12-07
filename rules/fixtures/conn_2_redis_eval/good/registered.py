SCRIPT = "return redis.call('GET', KEYS[1])"


def make_reader(redis):
    return redis.register_script(SCRIPT)


def evaluate(model, batch):
    return model.eval()
