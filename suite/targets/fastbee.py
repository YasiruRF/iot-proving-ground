from .unavailable import Unavailable


class Target(Unavailable):
    name = "fastbee"
    label = "FastBee"
    why = "the project publishes no Docker image; the only one on Docker Hub is an unofficial upload by a private person"
