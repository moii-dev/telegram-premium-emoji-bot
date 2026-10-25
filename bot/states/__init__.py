from aiogram.fsm.state import State, StatesGroup


class Flow(StatesGroup):
    new_title = State()
    add = State()
    delete = State()
    photo = State()
    title = State()
    confirm_pack = State()
    rename = State()
    clip = State()
