import unittest
from types import SimpleNamespace

from boxemu.recipes import (KEEP_ALIVE, Mount, NewContainer, Port, recipe_for, recommend, review,
                            split_image, suggest_name, suggest_port, warnings)


def free(*busy):
    return lambda port, proto="tcp": port not in busy


class RecipesTest(unittest.TestCase):
    def test_images(self):
        for image, parts in (("postgres:17", ("postgres", "17")), ("alpine", ("alpine", "")),
                             ("registro:5000/app", ("registro:5000/app", "")),
                             ("registro:5000/app:1", ("registro:5000/app", "1")),
                             ("a/b@sha256:ff", ("a/b", "sha256:ff"))):
            self.assertEqual(split_image(image), parts)
        self.assertEqual(recipe_for("docker.io/library/redis:7").label, "Redis")
        self.assertIsNone(recipe_for("alguien/postgres:17"))
        self.assertEqual(recipe_for("postgres:17").data, ("/var/lib/postgresql/data",))
        for tag in ("postgres:18", "postgres:18-alpine", "postgres", "postgres:latest"):
            self.assertEqual(recipe_for(tag).data, ("/var/lib/postgresql",), tag)

    def test_suggestions(self):
        self.assertEqual(suggest_port(80, {8080}, free(8081)), 8082)
        self.assertEqual(suggest_name("grafana/grafana:1", {"grafana"}), "grafana-2")
        spec, why = recommend("postgres:17", "bd", None, {5432}, free())
        self.assertEqual(spec.ports, (Port(5433, 5432),))
        self.assertEqual(spec.mounts, (Mount("bd-datos", "/var/lib/postgresql/data"),))
        self.assertEqual((spec.env[0][0], spec.restart), ("POSTGRES_PASSWORD", "unless-stopped"))
        self.assertGreater(len(spec.env[0][1]), 12)
        self.assertIn("ocupado", why[0])
        self.assertEqual((spec.problem(), warnings(spec, free=free())), ("", []))
        self.assertEqual(recommend("alpine:3", "a", free=free())[0].command, KEEP_ALIVE)
        details = {"Config": {"ExposedPorts": {"9000/tcp": {}, "53/udp": {}}, "Volumes": {"/v": {}}}}
        spec, _ = recommend("otra/app:1", "app", details, free=free())
        self.assertEqual(spec.ports, (Port(8053, 53, "udp"), Port(9000, 9000)))
        self.assertEqual(spec.mounts, (Mount("app-datos", "/v"),))

    def test_warnings(self):
        spec = NewContainer("bd", "postgres", (Port(5432, 5432, local=False), Port(99, 80)))
        text = "\n".join(warnings(spec, {99}, {"bd"}, free=free()))
        for part in ("llamado «bd»", "toda la red", "99 de este equipo ya", "Sin volumen", "POSTGRES_PASSWORD",
                     "versión fija"):
            self.assertIn(part, text)
        reuse = NewContainer("x", "alpine:3", mounts=(Mount("v", "/v"),))
        self.assertIn("ya existe", warnings(reuse, volumes={"v"}, free=free())[0])

    def test_problems(self):
        good = {"name": "app", "image": "nginx:1"}
        for bad in ({"name": "a b"}, {"image": "Mala Imagen"}, {"image": "../x"},
                    {"ports": (Port(1, 2), Port(1, 3))}, {"mounts": (Mount("v", "datos"),)},
                    {"mounts": (Mount("a/b", "/x"),)}, {"env": (("A=B", "c"),)}, {"command": "echo 'x"}):
            self.assertTrue(NewContainer(**good | bad).problem(), bad)

    def test_api_body(self):
        body = NewContainer("a", "alpine:3", (Port(80, 8080), Port(81, 8080, "tcp", False)),
                            (Mount("/srv", "/x", True), Mount("v", "/y")), (("A", "b=c"),), "echo 'dos palabras'",
                            "always", 128).to_api()
        host = body["HostConfig"]
        self.assertEqual(host["PortBindings"]["8080/tcp"], [{"HostIp": "127.0.0.1", "HostPort": "80"},
                                                            {"HostIp": "", "HostPort": "81"}])
        self.assertEqual([m["Type"] for m in host["Mounts"]], ["bind", "volume"])
        self.assertEqual((body["Cmd"], body["Env"], host["Memory"]),
                         (["echo", "dos palabras"], ["A=b=c"], 128 * 2**20))
        self.assertNotIn("Init", host)

    def test_review(self):
        c = SimpleNamespace(image="postgres:16", mounts=(), ports=("5432 → 5432/tcp",))
        self.assertEqual(len(review(c)), 2)
        c = SimpleNamespace(image="postgres:16", mounts=(("/d", "v"),),
                            ports=("5432 → 5432/tcp (solo este equipo)",))
        self.assertEqual(review(c), [])


if __name__ == "__main__":
    unittest.main()
