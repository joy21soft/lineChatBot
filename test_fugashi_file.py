import fugashi

tagger = fugashi.Tagger()
text = "私は学生です。"
with open("test_out.txt", "w", encoding="utf-8") as f:
    for word in tagger(text):
        f.write(f"Surface: {word.surface}\n")
        f.write(f"Feature: {word.feature}\n")
        f.write(f"Kana: {getattr(word.feature, 'kana', 'N/A')}\n")
        f.write("---\n")
