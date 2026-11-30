"""Recognize training commands and questions before authorizing an activity prediction."""
import re


_MODEL_ZH = r'(?:一个|新的|这个|我的)?\s*(?:分子)?活性(?:(?:预测|分类|回归)*模型|分类器|回归器)'
_MODEL_EN = (r'(?:(?:an?|the|my)\s+)?(?:new\s+)?activity\s+'
             r'(?:(?:(?:prediction|classification|regression)\s+)*model|classifier|regressor)\b')
ACTIVITY_TRAINING_QUESTION = re.compile(
    rf'(?:请问\s*)?(?:(?:如何|怎么)训练\s*{_MODEL_ZH}|'
    rf'(?:[A-Za-z0-9@#=()\[\].+/-]+\s*的)?{_MODEL_ZH}\s*(?:如何|怎么)训练|'
    rf'训练\s*{_MODEL_ZH}\s*(?:通常|一般|至少)?需要(?:多少(?:训练)?(?:数据|样本)|哪些(?:数据)?列))|'
    rf'(?:how\s+(?:much\s+(?:training\s+)?data|many\s+(?:training\s+)?samples)|'
    rf'(?:which|what)\s+columns)\s+(?:do\s+(?:I|we)\s+need|(?:is|are)\s+(?:needed|required))'
    rf'\s+to\s+train\s+{_MODEL_EN}|how\s+(?:do|can)\s+(?:I|we)\s+train\s+{_MODEL_EN}',
    re.I)
_TRAIN_COMMAND = re.compile(
    rf'(?:请帮我|请|帮我|我想|先)?(?:用.{{0,96}}(?:CSV|文件|数据|样本|训练集)\s*)?'
    rf'(?:重新)?训练\s*{_MODEL_ZH}|'
    rf'(?:(?:please|can you|I (?:want|would like) to)\s+)?(?:re)?train\s+{_MODEL_EN}', re.I)


def requests_activity_training(text):
    from src.agent.planning.request_parsing import positive_intent_text
    clauses = re.split(r'[，,；;。!?！？\n]|\.(?=\s|$)', positive_intent_text(text))
    return any(_TRAIN_COMMAND.match(clause) and not ACTIVITY_TRAINING_QUESTION.fullmatch(clause)
               for clause in (part.strip() for part in clauses))
