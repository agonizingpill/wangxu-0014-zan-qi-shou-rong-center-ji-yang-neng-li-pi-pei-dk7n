"""Repeatable synthetic intake, caregiver capacity and observed training pairs."""


def seed(conn):
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO animals(code,species,weight_kg,quiet_days,needs_isolation,arrived_on) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            [
                ("CAT-TAO", "cat", 4.8, 5, True, "2026-11-23"),
                ("CAT-MEI", "cat", 5.3, 4, True, "2026-11-24"),
                ("DOG-GU", "dog", 17, 8, False, "2026-11-25"),
            ],
        )
        cursor.executemany(
            "INSERT INTO foster_homes(code,species,max_weight_kg,quiet_days,isolation_room,capacity) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            [
                ("HOME-QIN", "cat", 9, 10, True, 1),
                ("HOME-TAN", "cat", 6, 6, False, 2),
                ("HOME-JIN", "cat", 10, 12, True, 2),
                ("HOME-LIN", "dog", 25, 10, False, 1),
            ],
        )
        examples = []
        for species, size in [("cat", 6), ("dog", 22)]:
            for index in range(40):
                weight = round(size * (.48 + (index % 8) * .07), 2)
                quiet_needed = 3 + (index % 5)
                quiet_offered = 4 + ((index * 7) % 12)
                isolation_needed = index % 3 == 0
                isolation_offered = index % 4 != 2
                completed = (
                    quiet_offered - quiet_needed >= 2
                    and weight / size < .91
                    and (not isolation_needed or isolation_offered)
                    and index not in {11, 27}
                )
                examples.append((f"EX-{species}-{index:02}", species, weight, size,
                                 quiet_needed, quiet_offered, isolation_needed, isolation_offered, completed))
        cursor.executemany(
            "INSERT INTO placement_examples(code,species,weight_kg,weight_limit,quiet_needed,quiet_offered,"
            "isolation_required,isolation_offered,completed) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT DO NOTHING",
            examples,
        )
