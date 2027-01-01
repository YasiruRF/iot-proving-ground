from .unavailable import Unavailable


class Target(Unavailable):
    name = "sagooiot"
    label = "SagooIoT"
    why = "the project publishes no Docker image or compose file; the only images on Docker Hub are unofficial uploads by a private person"
