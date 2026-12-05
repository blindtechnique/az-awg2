"""Client-only TestA. The public Initial is checked offline by tests/testa_quic.py."""
import base64
import sys

MARKER = "# awg-client-preset = testa"
# Original TestA on MTS, identical in the working 2.0 and 3.1 profiles.
# Only the public UDP payload. No AWG keys or endpoint are part of it.
INITIAL = base64.b64decode(
    "xAAAAAEI7IvYfFjjfIkIcH+5/tT8gSUARJYHBuQHPQO/Iq9H+HWoA3ELE3PB6ccpWLpJzr9eygl8wtf4"
    "Qq/aWFz+th0f3tnwpSffE1QLzNQbbsi4il89uyMqjPHweFJERMhPSF+RWR88Re2r9U9v+V9YXWJr3PZ8"
    "dfIGk5dXqws/U+HuADiwU056nri8wp4ewcNNaf6HiI6XyDDQjtgb7ujCW16eYkBMfl4dyyfgsqrsgR3l"
    "PANneJPaC+iCwsIdp9CwP5tijRS1gA3uz31RMfcoggEZ/7ypT6VglakB5LkagVP9vVPDLirBeOWOYB2w"
    "AthiXguT2/6mlbwo+Coi+Of2YOzALhLIoeFuGESuambKz1ezeRNracm5EWy+JFx2wg1G42n78MXvi1eS"
    "jC+vrG80+fhhRFZJWV2fMYcuMPf5KXqYX4z9s+gFSWMV35D9jTFsNSOjdHevxALV6XLwl6HNnyxmTQGH"
    "+KdZMREWKe+kWzAPJLWOwRUvxyYPVuZ65qR2wbldFrteli+CkoLOQC7SjGTaYHAi2nvLB/7kZTqUhBBk"
    "CSOiM2/78EbLgwf9QhrmG33YswmFdw3Q1NEFsMoQQ1sljGT9q4WTbHIwW6eDAk7/7bCYxr0rdBD8a72m"
    "PP3rPJvum2qMcsM+6zlhdY6m7Ah7R+A0F3Vn9TpqGvoEZaAnOT8+n2UPANrGzSCjO6IG6gT6LpCT57G4"
    "tJtkXp26ft29YlbEYPkQVjK7ncdKAluJQ2rZW1XExLYW+58kidKMq3izm9AeicNR5wqHJa12JOt7kvhd"
    "cJN+l1Fw898mc3EAvzH4tZCPVgQhPKS5ks56dGI0VF2gfc0rsZ8S+c5YuEYhTTE+vKJg6gFnosmAolXJ"
    "QcX8mp5e9GNSOk/TT2EKBTofhyn27Srdk5CLEEd/vkKtXBQizdTyTLebNPmBWjmXACbGXNbkObV/Hvu9"
    "aV8PiLujxsugbkEq6SUTf8US93uSbtdujS5fkyaakBCG7eZnEbSZjfLj6g0PoP5DtZKCD55IwD8Sv2oJ"
    "HD/PRilln7Cr4F8FLIf5mC/i/nrDvvRlXd019VwkKTiJ8AW82L96mRZsBolPdxT91xSAek1L45nkcnBG"
    "qQ43+7Y9Jln9S35hVK8rWaBRokOnLYSqG4bj5KR6kPcqmoji7TxE1ecawWXgUAXiuYUY3CSRtYNEQ3NJ"
    "hrqqs0TiIHuyWrQ/HXkuWbu4wJuI+W2Zoh1vjNmNKyGTxNSAYKm3R/rS2jbp/iIDP6w27LIWYSliu4Du"
    "54jMt50rw7VRWxh2Q1z6O7sn/CASQjP0ZPsrNfChONN4CEY63hH/OshuNhBfDLC6efhXVof5eAo6Soe/"
    "hYa62+Jij5lXbq/Tj2FT6bD6ujn8RRbWAYQiFiFDkjrQWqTMTcDMfVNGUnHJqGk09acUtTglQi8nRXHZ"
    "7/7w9F3OMEViXzT0tSZpddqbC43W4dEJWDZDjQcA4CZ9g+YOjgUO0sLgIM4hc/NHVRDNh7a6E+UlgZy4"
    "cyD/SZdAohb8AXzlmZ5gOWTKdSiycspTRc5NFc8zQixwMIcRQcn6rTElOmuxTKYpYu7q9TWZjwbmewBX"
)


def render(block):
    # Keep all shared fields, including future additions to the layer profile.
    own = {"Jc", "Jmin", "Jmax", "I1", "I2", "I3", "I4", "I5"}
    shared = [line for line in block.splitlines() if line.partition("=")[0].strip() not in own]
    return "\n".join(["Jc = 0", "Jmin = 16", "Jmax = 120", *shared,
                      "I1 = <b 0x" + INITIAL.hex() + ">"])


if __name__ == "__main__":
    print(MARKER)
    print()
    print(render(sys.stdin.read()))
