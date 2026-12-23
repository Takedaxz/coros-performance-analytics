from src.metrics.derived import (
    compute_cardio_fitness_age,
    compute_daily_strain,
    compute_recovery_score,
)


def test_recovery_score_uses_70_as_the_personal_baseline() -> None:
    assert compute_recovery_score(-0.69, 0.70) == 61.3
    assert compute_recovery_score(0, 0) == 70.0
    assert compute_recovery_score(1, 1) == 70.0
    assert compute_recovery_score(None, 1) == 57.5
    assert compute_recovery_score(-5, 5) == 7.5
    assert compute_recovery_score(-6, 6) == 0.0
    assert compute_recovery_score(5, -5) == 100.0
    assert compute_recovery_score(None, None) is None


def test_daily_strain_is_training_load_dominant_without_double_counting_movement() -> None:
    assert compute_daily_strain(0) == 0.0
    assert compute_daily_strain(0, steps=10_000, active_calories=500) == 0.6
    assert compute_daily_strain(100, steps=10_000, active_calories=500) == 9.6
    assert compute_daily_strain(500, steps=10_000, active_calories=500) == 19.6
    assert compute_daily_strain(1_000, steps=10_000, active_calories=500) == 20.5


def test_cardio_fitness_age_uses_sex_specific_hunt_reference() -> None:
    assert compute_cardio_fitness_age(vo2max=60, sex="male") == 17
    assert compute_cardio_fitness_age(vo2max=54, sex="male") == 25
    assert compute_cardio_fitness_age(vo2max=43, sex="female") == 25
    assert compute_cardio_fitness_age(vo2max=51.5, sex="male") == 30
    assert compute_cardio_fitness_age(vo2max=15, sex="female") == 94
