from aiogram.fsm.state import State, StatesGroup


class Flow(StatesGroup):
    photo = State()
    title = State()
    rename = State()
    clip = State()
