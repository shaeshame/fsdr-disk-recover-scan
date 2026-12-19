"""200,000 invented entries, to check the window stays quick."""
import random

from filescav.model import Item


def made_up(count, seed=1):
    rnd = random.Random(seed)
    exts = "jpg png pdf txt docx zip mp4 mp3 xlsx dat".split()
    out = []
    for n in range(count):
        named = rnd.random() < 0.7
        out.append(Item(
            name=f"{'file' if named else 'Unknown'} {n:06}.{rnd.choice(exts)}",
            folder=f"Users/Person {n % 7}/Folder {n % 113}/Part {n % 11}", named=named,
            size=int(rnd.lognormvariate(12, 2)),
            modified=f"20{rnd.randint(10, 25)}-{rnd.randint(1, 12):02}-{rnd.randint(1, 28):02}",
            status=rnd.choice(("Good", "Good", "Good", "Unknown", "Poor")), reason="Made-up entry.", id=n,
            engines=("Sleuth Kit",) if named else ("PhotoRec",)))
    return out
