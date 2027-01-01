import setuptools


with open('README.md', 'r', encoding='utf-8') as f:
    long_description = f.read()


setuptools.setup(
    name='momonga',
    version='0.8.0',
    description='Python Route B Library: A Communicator for Low-voltage Smart Electric Energy Meters',
    long_description=long_description,
    long_description_content_type='text/markdown',
    url='https://github.com/nbtk/momonga',
    author='nbtk',
    license='MIT',
    classifiers=[
        'Development Status :: 4 - Beta',
        'Programming Language :: Python :: 3',
        'License :: OSI Approved :: MIT License',
        'Typing :: Typed',
    ],
    packages=setuptools.find_packages(exclude=['tests', 'tests.*']),
    package_data={'momonga': ['py.typed']},
    install_requires=[
        'pyserial~=3.5',
    ],
    python_requires='>=3.11',
)
