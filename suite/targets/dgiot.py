from .unavailable import Unavailable


class Target(Unavailable):
    name = "dgiot"
    label = "DGIOT"
    why = "its compose file uses an image that is built locally, and the only published one (dgiot/dgiot:4.7.1) is from November 2022"
