from evaluation.agent_stage68.diversity import compare


def test_confidence_and_broad_diversity_retain_explicit_and_learned_matches():
    result = compare()
    assert result["mixed"]["before"]["learned_matches"] == 4
    assert result["mixed"]["after"]["learned_matches"] == 2
    assert result["mixed"]["after"]["explicit_matches"] == 2
    assert result["mixed"]["after"]["category_count"] == 2
    assert result["learned_only_broad"]["before"]["categories"] == {"shopping": 4}
    assert result["learned_only_broad"]["after"]["learned_matches"] == 2
    assert result["learned_only_broad"]["after"]["category_count"] >= 2
    assert result["learned_only_broad"]["after"]["results"][0]["score"] < result["learned_only_broad"]["before"]["results"][0]["score"]
    assert result["shopping_only"]["after"]["categories"] == {"shopping": 4}
    assert result["disabled"]["before"] == result["disabled"]["after"]
    assert result["corrected"]["before"] == result["corrected"]["after"] == result["disabled"]["after"]
