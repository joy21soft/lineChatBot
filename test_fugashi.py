import fugashi

tagger = fugashi.Tagger()
text = "私は学生です。"
for word in tagger(text):
    print(f"Surface: {word.surface}")
    print(f"Feature: {word.feature}")
    print(f"Kana: {getattr(word.feature, 'kana', 'N/A')}")
    print("---")
